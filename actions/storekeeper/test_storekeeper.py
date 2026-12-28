import base64
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest import mock

import storekeeper

GOOD = """
app_source:
  path: apps/example
mobile_apps:
  - name: example-one
    android:
      application_id: org.example.one
      unit_test_task: testReleaseUnitTest
      bundle_task: bundleRelease
      bundle_path: app/build/outputs/bundle/release/app-release.aab
      upload_key_version: 00000000-0000-4000-8000-000000000000
      store_account: example-play
      gradle_properties:
        flavour: one
        on: "yes"
      version_code_offset: 5
      production:
        version_code: 41201
        rollout_fraction: 0.2
  - name: no-android
"""


ACCOUNTS = """
store_accounts:
  - name: first
    store: google-play
    service_account: publisher@first.iam.gserviceaccount.com
    workload_identity_provider: projects/1/locations/global/workloadIdentityPools/pool/providers/aws
    repositories:
      - repository: example/one
        application_ids: [org.example.one, org.example.two]
      - repository: example/three
        application_ids: [org.example.three]
  - name: second
    store: google-play
    service_account: publisher@second.iam.gserviceaccount.com
    workload_identity_provider: projects/2/locations/global/workloadIdentityPools/pool/providers/aws
"""


class StoreAccountsTest(unittest.TestCase):
    def test_accepted_beside_mobile_apps_and_alone(self):
        self.assertEqual(["example-one"], [app["name"] for app in storekeeper.parse(GOOD + ACCOUNTS)])
        self.assertEqual([], storekeeper.parse(ACCOUNTS))
        self.assertEqual(1, len(storekeeper.parse(GOOD + "store_accounts:\n")))
        for empty in ("app_source:", "mobile_apps:", "mobile_apps: []"):
            with self.subTest(empty=empty):
                self.assertEqual([], storekeeper.parse(f"{empty}\n{ACCOUNTS}"))

    def test_left_out_app_keys(self):
        self.assertEqual([], storekeeper.parse("store_accounts: []\n"))
        for text, message in (
            ("store_accounts:\n", "app_source is required"),
            ("app_source: {}\n" + ACCOUNTS, "app_source is required"),
        ):
            with self.subTest(text=text[:30]):
                with self.assertRaisesRegex(storekeeper.Failure, message):
                    storekeeper.parse(text)

    def test_unique_only_within_their_scope_and_ten_accounts(self):
        again = "    repositories:\n      - repository: example/one\n        application_ids: [org.example.one]\n"
        storekeeper.parse(ACCOUNTS + again)
        ten = "".join(
            f"  - {{name: a{n}, store: google-play, service_account: p@a{n}.iam.gserviceaccount.com, "
            "workload_identity_provider: projects/1/locations/global/workloadIdentityPools/p/providers/p}\n"
            for n in range(10))
        self.assertEqual([], storekeeper.parse("store_accounts:\n" + ten))

    def test_refused(self):
        for old, new, message in (
            ("store_accounts:", "mobile_apps: [{name: app}]\nstore_accounts:", "app_source is required"),
            ("store_accounts:", "app_source: false\nstore_accounts:", "mobile_apps is required"),
            ("store_accounts:", "mobile_apps: 0\nstore_accounts:", "app_source is required"),
            ("  - name: second", "  - name: second\n    owner: example/one", "unknown key owner"),
            ("store_accounts:", "owner: example/one\nstore_accounts:", "unknown key owner"),
            ("example/three\n", "example/three\n        owner: x\n", "unknown key owner"),
            ("name: second", "name: -second", "does not match"),
            ("  - name: first\n    store:", "  - store:", "name is required"),
            ("    store: google-play\n", "", "store is required"),
            ("    service_account: publisher@first.iam.gserviceaccount.com\n", "",
             "service_account is required"),
            ("    workload_identity_provider: projects/1/", "    #",
             "workload_identity_provider is required"),
            ("repository: example/three", "repository: three", "does not match"),
            ("repository: example/three\n        ", "", "repository is required"),
            ("[org.example.three]", "[three]", "does not match"),
            ("name: second", "name: first", "two store accounts are named first"),
            ("publisher@second", "publisher@first", "two store accounts have the service account"),
            ("store: google-play", "store: app-store", "must be google-play"),
            ("publisher@first.iam.gserviceaccount.com", "ada@example.com", "does not match"),
            ("projects/2/", "projects/two/", "does not match"),
            ("example/three", "EXAMPLE/one", "example/one is listed twice"),
            ("[org.example.three]", "[org.example.one]", "org.example.one is listed twice"),
            ("[org.example.three]", "org.example.three", "must be a list"),
            (ACCOUNTS[ACCOUNTS.index("    repositories:"):ACCOUNTS.index("  - name: second")],
             "    repositories: example/one\n", "repositories: must be a list"),
            (ACCOUNTS, "store_accounts: [" + "{}," * 11 + "]", "at most 10"),
        ):
            with self.subTest(new=new[:60]):
                self.assertIn(old, ACCOUNTS)
                with self.assertRaisesRegex(storekeeper.Failure, message):
                    storekeeper.parse(ACCOUNTS.replace(old, new, 1))


class ParseTest(unittest.TestCase):
    def refused(self, old, new, message):
        self.assertIn(old, GOOD)
        with self.assertRaisesRegex(storekeeper.Failure, message):
            storekeeper.parse(GOOD.replace(old, new, 1))

    def test_good_file(self):
        apps = storekeeper.parse(GOOD)
        self.assertEqual(["example-one"], [app["name"] for app in apps])
        self.assertEqual({"flavour": "one", "on": "yes"}, apps[0]["gradle_properties"])
        self.assertEqual(5, apps[0]["version_code_offset"])

    def test_unknown_key_at_any_level(self):
        self.refused("app_source:", "extra: 1\napp_source:", "unknown key extra")
        self.refused("  path:", "  extra: 1\n  path:", "unknown key extra")
        self.refused("    android:", "    ios: {}\n    android:", "unknown key ios")
        self.refused("      store_account:", "      extra: 1\n      store_account:", "unknown key extra")
        self.refused("        rollout_fraction:", "        extra: 1\n        rollout_fraction:",
                     "unknown key extra")

    def test_missing_or_empty_required_key(self):
        self.refused("      bundle_task: bundleRelease\n", "", "bundle_task is required")
        self.refused("bundleRelease\n", '""\n', "bundle_task is required")
        self.refused("        version_code: 41201\n", "", "version_code is required")
        with self.assertRaisesRegex(storekeeper.Failure, "mobile_apps is required"):
            storekeeper.parse("app_source: {path: a}\nmobile_apps: []")

    def test_duplicate_names_and_keys(self):
        self.refused("name: no-android", "name: example-one", "two mobile apps are named")
        self.refused("flavour: one", "flavour: one\n        flavour: two", "duplicate key: flavour")

    def test_patterns(self):
        self.refused("name: example-one", "name: Example", "does not match")
        self.refused("org.example.one", "example", "does not match")
        self.refused("org.example.one", '"org.example.one\\n"', "does not match")
        self.refused("testReleaseUnitTest", "test; rm", "does not match")
        self.refused("apps/example", "apps/../example", "no '..'")
        self.refused("apps/example", "/apps/example", "no '..' or empty")
        self.refused("00000000-0000-4000-8000-000000000000", "ABC", "does not match")
        self.refused("flavour: one", "flavour: 1", "must be a string")
        self.refused("version_code_offset: 5", "version_code_offset: -1", "whole number")
        self.refused("version_code_offset: 5", "version_code_offset: true", "whole number")
        self.refused("rollout_fraction: 0.2", "rollout_fraction: 0", "above 0")

    def test_not_yaml(self):
        for text in ("a: [", "a: 1\n---\nb: 2", "- a", "", "a: !!bool x", "a: " + "[" * 5000):
            with self.assertRaises(storekeeper.Failure):
                storekeeper.parse(text)


class InstrumentedTestKeyTest(unittest.TestCase):
    def task(self, written):
        line = f"      instrumented_test_task:{written}\n      bundle_task:"
        return storekeeper.parse(GOOD.replace("      bundle_task:", line))[0]["instrumented_test_task"]

    def test_accepted_or_absent(self):
        self.assertEqual("", storekeeper.parse(GOOD)[0]["instrumented_test_task"])
        self.assertEqual(":app:connectedDebugAndroidTest",
                         self.task(" :app:connectedDebugAndroidTest"))
        self.assertEqual("a" * 200, self.task(" " + "a" * 200))
        for null in ("", " ~", " null"):
            self.assertEqual("", self.task(null))

    def test_refused(self):
        for value in ('""', "1", "true", "[]", "[a]", "{}", "test; rm", '"a\\n"', "a" * 201):
            with self.subTest(value), self.assertRaisesRegex(
                    storekeeper.Failure, "instrumented_test_task: does not match"):
                self.task(" " + value)


class BuildTest(unittest.TestCase):
    """The build command, with stand-ins for Gradle and the Android tools."""

    APP = {"name": "one", "path": "app", "application_id": "org.example.one",
           "unit_test_task": "unit", "instrumented_test_task": "instrumented",
           "bundle_task": "bundle", "bundle_path": "out.aab", "gradle_properties": {},
           "version_code_offset": 0}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.log = os.path.join(self.root, "calls")
        os.makedirs(os.path.join(self.root, "workspace", "app"))
        os.makedirs(os.path.join(self.root, "bin"))
        open(self.log, "w").close()
        self.script("workspace/app/gradlew",
                    'echo "gradle $*" >> "$CALLS"\n'
                    '! kill -0 "$(cat "$CALLS.pid" 2>/dev/null)" 2>/dev/null '
                    '|| echo "$1" >> "$CALLS.alive"\n'
                    '[ "$1" != "$FAIL_TASK" ] || exit 1\n'
                    '[ "$1" != bundle ] || echo x > out.aab\n')
        self.script("bin/avdmanager", 'echo "avdmanager $ANDROID_AVD_HOME" >> "$CALLS"\n')
        # Not booted before the stand-in emulator has recorded itself.
        self.script("bin/adb",
                    'echo "$*" >> "$CALLS.adb"\n'
                    'case "$*" in *getprop*) [ ! -f "$CALLS.pid" ] || echo "$BOOTED";; esac\n')
        self.script("bin/emulator",
                    'echo "emulator $$ $*" >> "$CALLS"\n'
                    'echo "stand-in emulator log"\n'
                    'echo $$ > "$CALLS.pid"\n'
                    '[ -z "$EMULATOR_EXITS" ] || exit 3\n'
                    'exec sleep 60\n')
        for patcher in (
            mock.patch.dict(os.environ, {
                "PATH": f"{self.root}/bin:{os.environ['PATH']}", "CALLS": self.log,
                "BOOTED": "1", "FAIL_TASK": "", "EMULATOR_EXITS": "",
                "RUNNER_TEMP": f"{self.root}/temp", "GITHUB_WORKSPACE": f"{self.root}/workspace",
                "GITHUB_RUN_NUMBER": "412", "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_STEP_SUMMARY": f"{self.root}/summary"}),
            mock.patch.object(storekeeper, "BOOT_POLL", 0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def script(self, path, body):
        path = os.path.join(self.root, path)
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def build(self, **app):
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"SK_APP": json.dumps({**self.APP, **app})}), \
                contextlib.redirect_stdout(output):
            try:
                storekeeper.build()
                failure = None
            except storekeeper.Failure as error:
                failure = str(error)
        with open(self.log) as handle:
            calls = [line.split() for line in handle]
        # Whatever happened, no emulator is left running.
        for call in calls:
            if call[0] == "emulator":
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(call[1]), 0)
        return failure, calls, output.getvalue()

    def steps(self, calls):
        return [call[1] if call[0] == "gradle" else call[0] for call in calls]

    def bootstrap(self, body):
        """A bootstrap.sh in place of the committed wrapper, which it can restore."""
        project = os.path.join(self.root, "workspace", "app")
        os.rename(os.path.join(project, "gradlew"), os.path.join(project, "wrapper"))
        # Not executable, and only bash gets past its first line.
        self.script("workspace/app/bootstrap.sh",
                    '[[ $BASH_VERSION ]] || exit 9\necho bootstrap >> "$CALLS"\n' + body)
        os.chmod(os.path.join(project, "bootstrap.sh"), 0o644)

    def test_committed_wrapper_is_not_bootstrapped(self):
        self.script("workspace/app/bootstrap.sh", 'echo bootstrap >> "$CALLS"\nexit 1\n')
        failure, calls, _ = self.build(instrumented_test_task="")
        self.assertIsNone(failure)
        self.assertEqual(["unit", "bundle"], self.steps(calls))

    def test_bootstrap_generates_the_wrapper(self):
        self.bootstrap("mv wrapper gradlew\n")
        failure, calls, _ = self.build()
        self.assertIsNone(failure)
        self.assertEqual(["bootstrap", "unit", "avdmanager", "emulator", "instrumented", "bundle"],
                         self.steps(calls))

    def test_failing_bootstrap(self):
        # Fails even though it left a wrapper behind.
        self.bootstrap("mv wrapper gradlew\nexit 1\n")
        failure, calls, _ = self.build()
        self.assertEqual("bootstrap.sh in app of one failed", failure)
        self.assertEqual(["bootstrap"], self.steps(calls))

    def test_bootstrap_that_leaves_no_wrapper(self):
        self.bootstrap("")
        failure, calls, _ = self.build()
        self.assertEqual("bootstrap.sh in app of one left no gradlew", failure)
        self.assertEqual(["bootstrap"], self.steps(calls))

    def test_neither_wrapper_nor_bootstrap(self):
        os.remove(os.path.join(self.root, "workspace", "app", "gradlew"))
        failure, calls, _ = self.build()
        self.assertEqual("app of one has neither gradlew nor bootstrap.sh", failure)
        self.assertEqual([], calls)

    def test_order_and_properties(self):
        failure, calls, _ = self.build()
        self.assertIsNone(failure)
        self.assertEqual(["unit", "avdmanager", "emulator", "instrumented", "bundle"],
                         self.steps(calls))
        gradle = [call[2:] for call in calls if call[0] == "gradle"]
        self.assertEqual([gradle[0]] * 3, gradle)
        self.assertEqual(f"{self.root}/temp/storekeeper/avd", calls[1][1])
        self.assertIn("-no-window", calls[2])
        self.assertEqual("on", calls[2][calls[2].index("-accel") + 1])
        # The emulator ran during the instrumented tests only: not during the bundle task.
        with open(f"{self.log}.alive") as handle:
            self.assertEqual(["instrumented"], handle.read().split())
        with open(f"{self.log}.adb") as handle:
            self.assertEqual("kill-server", handle.read().splitlines()[-1])
        self.assertEqual("built", storekeeper.read_states()["one"]["result"])

    def test_no_emulator_without_the_task(self):
        failure, calls, _ = self.build(instrumented_test_task="")
        self.assertIsNone(failure)
        self.assertEqual(["unit", "bundle"], self.steps(calls))

    def test_failing_instrumented_test(self):
        with mock.patch.dict(os.environ, {"FAIL_TASK": "instrumented"}):
            failure, calls, _ = self.build()
        self.assertEqual("instrumented tests: Gradle task instrumented of one failed", failure)
        self.assertNotIn("bundle", self.steps(calls))
        self.assertEqual({}, storekeeper.read_states())

    def test_emulator_that_exits(self):
        with mock.patch.dict(os.environ, {"EMULATOR_EXITS": "1", "BOOTED": ""}):
            failure, calls, output = self.build()
        self.assertIn("emulator for one did not boot: it exited with status 3", failure)
        self.assertIn("stand-in emulator log", output)
        self.assertEqual(["unit", "avdmanager", "emulator"], self.steps(calls))

    def test_emulator_that_never_boots(self):
        with mock.patch.dict(os.environ, {"BOOTED": ""}), \
                mock.patch.object(storekeeper, "BOOT_TIMEOUT", 1):
            failure, calls, output = self.build()
        self.assertIn("did not boot: it had not booted after 1 seconds", failure)
        self.assertIn("stand-in emulator log", output)
        self.assertEqual(["unit", "avdmanager", "emulator"], self.steps(calls))


class VersionCodeTest(unittest.TestCase):
    def test_order_and_limits(self):
        self.assertEqual(41201, storekeeper.version_code(412, 1, 0))
        self.assertGreater(storekeeper.version_code(413, 1, 0), storekeeper.version_code(412, 99, 0))
        for run_number, attempt, offset in ((1, 100, 0), (21_000_000, 1, 0), (1, 1, 2_100_000_000)):
            with self.assertRaises(storekeeper.Failure):
                storekeeper.version_code(run_number, attempt, offset)


def varint(value):
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(number << 3 | 2) + varint(len(value)) + value


def attribute(name, value, namespace="", resource=None, compiled=None):
    out = (field(1, namespace) if namespace else b"") + field(2, name) + field(3, value)
    if resource:
        out += field(5, resource)
    if compiled is not None:
        out += field(6, field(7, field(6, compiled)))
    return out


def manifest(*attributes):
    return field(1, field(3, "manifest") + b"".join(field(4, a) for a in attributes))


PACKAGE = attribute("package", "org.example.one")


def code(value="41201", compiled=41201):
    return attribute("versionCode", value, storekeeper.ANDROID_NAMESPACE,
                     storekeeper.VERSION_CODE_ID, compiled)


# A manifest as `aapt2 link --proto-format --version-code 41201` writes it.
AAPT2_MANIFEST = base64.b64decode(
    "CpIECjkKB2FuZHJvaWQSKmh0dHA6Ly9zY2hlbWFzLmFuZHJvaWQuY29tL2Fway9yZXMvYW5kcm9pZBoCCAEaCG1hbmlmZXN0IhoS"
    "B3BhY2thZ2UaD29yZy5leGFtcGxlLm9uZSJSCipodHRwOi8vc2NoZW1hcy5hbmRyb2lkLmNvbS9hcGsvcmVzL2FuZHJvaWQSEWNv"
    "bXBpbGVTZGtWZXJzaW9uGgIzNiICCAEo8oqECDIEOgIwJCIoEhhwbGF0Zm9ybUJ1aWxkVmVyc2lvbkNvZGUaAjM2IgIIATIEOgIw"
    "JCJQCipodHRwOi8vc2NoZW1hcy5hbmRyb2lkLmNvbS9hcGsvcmVzL2FuZHJvaWQSGWNvbXBpbGVTZGtWZXJzaW9uQ29kZW5hbWUa"
    "AjE2KPOKhAgiKBIYcGxhdGZvcm1CdWlsZFZlcnNpb25OYW1lGgIxNiICCAEyBDoCMBAiUQoqaHR0cDovL3NjaGVtYXMuYW5kcm9p"
    "ZC5jb20vYXBrL3Jlcy9hbmRyb2lkEgt2ZXJzaW9uQ29kZRoFNDEyMDEiAggBKJuEhAgyBjoEMPHBAipiCloaC2FwcGxpY2F0aW9u"
    "IksKKmh0dHA6Ly9zY2hlbWFzLmFuZHJvaWQuY29tL2Fway9yZXMvYW5kcm9pZBIHaGFzQ29kZRoFZmFsc2UiAggBKIyAhAgyBDoC"
    "QAAaBAgBEF8aAggB")


class BundleTest(unittest.TestCase):
    def identity(self, data, *extra):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "bundle.aab")
            with zipfile.ZipFile(path, "w") as bundle:
                bundle.writestr("base/manifest/AndroidManifest.xml", data)
                for name in extra:
                    bundle.writestr(name, "x")
            return storekeeper.bundle_identity(path)

    def test_identity(self):
        self.assertEqual(("org.example.one", 41201), self.identity(manifest(PACKAGE, code())))

    def test_identity_of_a_manifest_from_aapt2(self):
        self.assertEqual(("org.example.one", 41201), self.identity(AAPT2_MANIFEST))

    def test_refusals(self):
        for data in (
            manifest(PACKAGE),
            manifest(code()),
            manifest(PACKAGE, code(), code()),
            manifest(PACKAGE, code(compiled=7)),
            manifest(PACKAGE, code(compiled=None)),
            manifest(PACKAGE, attribute("other", "1", resource=storekeeper.VERSION_CODE_ID), code()),
            manifest(PACKAGE, code(), attribute("versionCodeMajor", "1")),
            b"\x0a\xff",
        ):
            with self.assertRaises(storekeeper.Failure):
                self.identity(data)

    def test_signed_bundle(self):
        with self.assertRaisesRegex(storekeeper.Failure, "already signed"):
            self.identity(manifest(PACKAGE, code()), "META-INF/CERT.RSA")


class PushJobTest(unittest.TestCase):
    """What the push job refuses and what it writes."""

    APP = {"name": "one", "application_id": "org.example.one", "version_code_offset": 0,
           "upload_key_version": "00000000-0000-4000-8000-000000000000"}
    SUBJECT = "repo:org/app:ref:refs/heads/main"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        claims = base64.urlsafe_b64encode(json.dumps({"sub": self.SUBJECT}).encode()).decode()
        for patcher in (
            mock.patch.dict(os.environ, {
                "RUNNER_TEMP": directory.name, "SK_APP": json.dumps(self.APP),
                "GITHUB_RUN_NUMBER": "412", "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_SHA": "0" * 40, "GITHUB_RUN_ID": "7"}),
            mock.patch.object(storekeeper, "oidc_token", return_value=f"h.{claims.rstrip('=')}.s"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(storekeeper, "summary")
        self.summary = patcher.start()
        self.addCleanup(patcher.stop)

    def built(self, data=manifest(PACKAGE, code()), extra=(), **change):
        self.bundle = storekeeper.work("bundle", "one.aab")
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("base/manifest/AndroidManifest.xml", data)
            for name in extra:
                archive.writestr(name, "x")
        storekeeper.write_state({
            "name": "one", "result": "built", "build_attempt": 1, "version_code": 41201,
            "unsigned_sha256": storekeeper.sha256(self.bundle), **change})

    def run_command(self, command, returncode=0, stderr="", only=""):
        """The command's S3 calls, each with the bytes it wrote."""
        calls = []

        def run(arguments, **_):
            def option(name):
                return arguments[arguments.index(name) + 1]

            body = None
            if arguments[2] == "put-object":
                with open(option("--body"), "rb") as handle:
                    body = handle.read()
            calls.append((arguments[2], option("--bucket"), option("--region"),
                          option("--key"), body))
            failed = option("--key").endswith(only)
            return mock.Mock(returncode=returncode if failed else 0, stderr=stderr)

        with mock.patch.object(storekeeper.subprocess, "run", run):
            command()
        return calls

    def test_what_is_written(self):
        self.built()
        with open(self.bundle, "rb") as handle:
            bundle = handle.read()
        calls = self.run_command(storekeeper.push)
        prefix = f"unsigned/{self.SUBJECT}/one/41201/"
        where = ("put-object", "mkmba-storekeeper-mobile-builds-use2", "us-east-2")
        self.assertEqual([(*where, prefix + "bundle.aab"), (*where, prefix + "record.json")],
                         [call[:4] for call in calls])
        self.assertEqual(bundle, calls[0][4])
        self.assertEqual({
            "mobile_app": "one", "platform": "android", "application_id": "org.example.one",
            "version_code": 41201, "commit": "0" * 40, "run_id": 7, "run_attempt": 1,
            "upload_key_version": self.APP["upload_key_version"],
            "bundle_sha256": hashlib.sha256(bundle).hexdigest(),
        }, json.loads(calls[1][4]))
        self.assertEqual("pushed", storekeeper.read_states()["one"]["result"])
        self.summary.assert_called_once_with(
            "`one`: pushed, version code 41201, unsigned bundle SHA-256 "
            f"`{hashlib.sha256(bundle).hexdigest()}`")

    def test_a_repeat_writes_the_same_bytes(self):
        self.built()
        first = self.run_command(storekeeper.push)
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "3"}):
            self.assertEqual(first, self.run_command(storekeeper.push))

    def test_a_failed_write(self):
        for file in ("bundle.aab", "record.json"):
            self.built()
            with self.assertRaisesRegex(storekeeper.Failure, f"cannot write .*{file}: down"):
                self.run_command(storekeeper.push, 1, "down", only=file)
            self.assertEqual("built", storekeeper.read_states()["one"]["result"])

    def refused(self, message):
        with mock.patch.object(storekeeper.subprocess, "run") as run:
            with self.assertRaisesRegex(storekeeper.Failure, message):
                storekeeper.push()
        run.assert_not_called()

    def test_failed_or_missing_build(self):
        self.refused("did not produce a bundle")
        storekeeper.write_state({"name": "one", "result": "failed"})
        self.refused("did not produce a bundle")

    def test_version_code_the_run_did_not_give(self):
        self.built(version_code=99999)
        self.refused("did not give it")
        self.built(build_attempt=3, version_code=41203)
        self.refused("has not had")

    def test_digest_mismatch(self):
        self.built(unsigned_sha256="0" * 64)
        self.refused("not the one the build job reported")

    def test_bundle_that_ignored_what_it_was_given(self):
        self.built(manifest(attribute("package", "org.example.two"), code()))
        self.refused("the build was given org.example.one")
        self.built(manifest(PACKAGE, code("7", 7)))
        self.refused("version code 7")
        self.built(extra=("META-INF/CERT.RSA",))
        self.refused("already signed")

class CallTest(unittest.TestCase):
    URL = "https://storekeeper.example.ts.net"

    def call(self, *outcomes, url=URL):
        opener = mock.Mock()
        opener.open.side_effect = outcomes
        with mock.patch.object(urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(storekeeper, "oidc_token", return_value="t") as token, \
                mock.patch.object(storekeeper, "RETRY_DELAYS", (0,)), \
                mock.patch.dict(os.environ, {"SK_SERVICE_URL": url}):
            try:
                return storekeeper.call("results", {}), token.call_count
            except storekeeper.Failure as failure:
                return str(failure), token.call_count

    def test_retries_with_a_new_token_while_unreachable(self):
        answer = io.BytesIO(b'{"failed": false}')
        self.assertEqual(({"failed": False}, 2), self.call(http_error(503), answer))
        message, tries = self.call(urllib.error.URLError("down"), http_error(503))
        self.assertEqual(2, tries)
        self.assertIn("could not be reached", message)

    def test_no_token_leaves_for_another_address(self):
        for url in ("https://example.org", "http://storekeeper.example.ts.net",
                    "https://storekeeper.example.ts.net.example.org"):
            message, tries = self.call(url=url)
            self.assertEqual(0, tries)
            self.assertIn("STOREKEEPER_URL", message)

    def test_a_call_without_a_body_is_a_get(self):
        opener = mock.Mock()
        opener.open.return_value = io.BytesIO(b'{"commit": null}')
        with mock.patch.object(urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(storekeeper, "oidc_token", return_value="t") as token, \
                mock.patch.dict(os.environ, {"SK_SERVICE_URL": self.URL}):
            self.assertEqual({"commit": None}, storekeeper.call("declarations"))
        request = opener.open.call_args.args[0]
        self.assertEqual(("GET", None), (request.get_method(), request.data))
        token.assert_called_once_with("storekeeper")

    def test_a_refusal_is_not_retried(self):
        message, tries = self.call(http_error(403))
        self.assertEqual(1, tries)
        self.assertIn("refused the call: HTTP 403", message)


def http_error(status):
    return urllib.error.HTTPError("u", status, "", {}, io.BytesIO(b"why"))


def sha(letter):
    return letter * 40


class DeclareTest(unittest.TestCase):
    """The declare command, with stand-ins for GitHub's API and the service."""

    OLD, FIRST, SECOND = sha("a"), sha("b"), sha("c")

    def commit(self, identity, message="change\n\nbody", login="octocat"):
        return {"sha": identity, "author": {"login": login} if login else None,
                "commit": {"message": message, "author": {"name": "A Name"}}}

    def setUp(self):
        self.accepted = self.OLD
        self.histories = {
            self.SECOND: [self.commit(self.SECOND, '"$(id)" ${{ x }}\r\nbody', login=None),
                          self.commit(self.FIRST), self.commit(self.OLD)],
            self.OLD: [self.commit(self.OLD)],
        }
        self.pulls = [{"number": number, "merged_at": merged, "base": {"ref": base}}
                      for number, merged, base in (
                          (5, "2025-01-01T00:00:00Z", "other"), (6, "2026-02-01T00:00:00Z", "main"),
                          (7, "2026-01-01T00:00:00Z", "main"), (8, None, "main"))]
        self.reviews = [{"user": {"login": user}, "state": state} for user, state in (
            ("yes", "APPROVED"), ("yes", "COMMENTED"), ("changed", "APPROVED"),
            ("changed", "CHANGES_REQUESTED"), ("gone", "DISMISSED"))]
        self.errors = {}
        self.asked = []
        for patcher in (
            mock.patch.dict(os.environ, {"GITHUB_SHA": self.SECOND, "GITHUB_REF_NAME": "main",
                                         "GITHUB_API_URL": "https://api.example",
                                         "GITHUB_REPOSITORY": "org/app", "GH_TOKEN": "t"}),
            mock.patch.object(storekeeper, "read_storekeeper_file", return_value="file"),
            mock.patch.object(storekeeper, "call", self.call),
            mock.patch.object(storekeeper, "append"),
            mock.patch.object(urllib.request, "urlopen", self.urlopen),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, route, body=None, **_):
        if body is None:
            if isinstance(self.accepted, Exception):
                raise self.accepted
            return {"commit": self.accepted}
        self.body = body
        return {"failed": False, "summary": "ok"}

    def urlopen(self, request, timeout):
        path = request.full_url.removeprefix("https://api.example/repos/org/app/")
        self.asked.append(path)
        for part, error in self.errors.items():
            if part in path:
                raise error
        if path.startswith("commits?"):
            query = urllib.parse.parse_qs(path.partition("?")[2])
            self.assertEqual([".mkmba/storekeeper.yaml"], query["path"])
            answer = self.histories[query["sha"][0]]
        elif "/reviews?" in path:
            answer = self.reviews
        else:
            answer = self.pulls
        return io.BytesIO(json.dumps(answer).encode())

    def declare(self):
        output = io.StringIO()
        self.body = None
        with contextlib.redirect_stdout(output):
            storekeeper.declare()
        self.assertEqual("file", self.body["storekeeper_file"])
        return self.body["commits"], output.getvalue()

    def test_commits_sent_and_their_order(self):
        commits, output = self.declare()
        self.assertEqual([
            {"sha": self.FIRST, "author": "octocat", "message": "change", "pull_request": 7,
             "approvers": ["yes"]},
            {"sha": self.SECOND, "author": "A Name", "message": '"$(id)" ${{ x }}',
             "pull_request": 7, "approvers": ["yes"]},
        ], commits)
        self.assertNotIn("::warning::", output)
        self.assertEqual(1, sum("/reviews" in path for path in self.asked))

    def test_long_text_is_cut(self):
        self.histories[self.SECOND][1] = self.commit(self.FIRST, "m" * 9000, login=None)
        self.histories[self.SECOND][1]["commit"]["author"]["name"] = "n" * 9000
        first = self.declare()[0][0]
        self.assertEqual(("n" * 500, "m" * 500), (first["author"], first["message"]))

    def test_nothing_new(self):
        self.accepted = self.SECOND
        self.assertEqual([], self.declare()[0])
        self.assertEqual([], self.asked)

    def test_only_the_newest_commits(self):
        with mock.patch.object(storekeeper, "MAX_COMMITS", 1):
            commits, output = self.declare()
        self.assertEqual([self.SECOND], [c["sha"] for c in commits])
        self.assertIn("::warning::", output)

    def test_null_commit(self):
        self.accepted = None
        self.assertEqual([self.SECOND], [c["sha"] for c in self.declare()[0]])
        # The run's commit did not change the file: nothing is sent.
        self.histories[self.SECOND] = self.histories[self.SECOND][1:]
        self.assertEqual([], self.declare()[0])

    def test_failed_get_or_unknown_commit(self):
        for accepted, error in ((storekeeper.Failure("down"), {}), ("not a sha", {}),
                                (self.OLD, {f"sha={self.OLD}": http_error(404)})):
            self.accepted, self.errors = accepted, error
            commits, output = self.declare()
            self.assertEqual([self.SECOND], [c["sha"] for c in commits])
            self.assertIn("::warning::", output)

    def test_no_access_to_pull_requests(self):
        self.errors = {"/pulls": http_error(403)}
        commits, output = self.declare()
        self.assertEqual([(self.FIRST, None, []), (self.SECOND, None, [])],
                         [(c["sha"], c["pull_request"], c["approvers"]) for c in commits])
        self.assertIn("pull-requests: read", output)
        self.assertEqual(1, sum("/pulls" in path for path in self.asked))

    def test_reviews_that_time_out(self):
        self.errors = {"/reviews": TimeoutError("slow")}
        commits, output = self.declare()
        self.assertEqual([(7, []), (7, [])],
                         [(c["pull_request"], c["approvers"]) for c in commits])
        self.assertIn("slow", output)

    def test_too_many_reviews(self):
        self.reviews = [{"user": {"login": "yes"}, "state": "APPROVED"}] * 100
        commits, output = self.declare()
        self.assertEqual([(7, []), (7, [])],
                         [(c["pull_request"], c["approvers"]) for c in commits])
        self.assertEqual(5, sum("/reviews" in path for path in self.asked))
        self.assertEqual(1, output.count("::warning::"))

    def test_answer_without_a_commit(self):
        for answer in ({}, []):
            with mock.patch.object(storekeeper, "call", return_value=answer), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertIsNone(storekeeper.accepted_commit())
            self.assertIn("the service's answer has no 'commit'", output.getvalue())

    def test_github_failing(self):
        for error in (http_error(429), urllib.error.URLError("down")):
            self.errors = {"commits": error}
            commits, output = self.declare()
            self.assertEqual([], commits)
            self.assertIn("::warning::", output)

    def test_time_limit(self):
        with mock.patch.object(storekeeper, "LOOKUP_SECONDS", 0):
            self.assertEqual([], self.declare()[0])
        self.assertEqual([], self.asked)


class ResultsTest(unittest.TestCase):
    def test_results(self):
        apps = [{"name": n, "upload_key_version": k} for n, k in
                (("pushed-app", "v"), ("not-pushed", "v"), ("built", ""), ("lost", ""))]
        states = {
            "pushed-app": {"result": "pushed", "version_code": 101},
            "not-pushed": {"result": "built", "version_code": 101},
            "built": {"result": "built"},
        }
        self.assertEqual([
            {"name": "pushed-app", "result": "pushed", "version_code": 101},
            {"name": "not-pushed", "result": "failed"},
            {"name": "built", "result": "built"},
            {"name": "lost", "result": "failed"},
        ], storekeeper.results(apps, states))


if __name__ == "__main__":
    unittest.main()
