import base64
import contextlib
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


class SigningJobTest(unittest.TestCase):
    """What the signing job refuses before it asks for a token or touches a key, and its S3 calls."""

    APP = {"name": "one", "application_id": "org.example.one", "version_code_offset": 0,
           "upload_key_version": "00000000-0000-4000-8000-000000000000"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = mock.patch.dict(os.environ, {
            "RUNNER_TEMP": directory.name, "SK_APP": json.dumps(self.APP),
            "GITHUB_RUN_NUMBER": "412", "GITHUB_RUN_ATTEMPT": "2"})
        environment.start()
        self.addCleanup(environment.stop)

    def built(self, data=manifest(PACKAGE, code()), **change):
        bundle = storekeeper.work("bundle", "one.aab")
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("base/manifest/AndroidManifest.xml", data)
        storekeeper.write_state({
            "name": "one", "result": "built", "build_attempt": 1, "version_code": 41201,
            "unsigned_sha256": storekeeper.sha256(bundle), **change})

    def refused(self, message):
        with mock.patch.object(storekeeper, "oidc_token") as token:
            with self.assertRaisesRegex(storekeeper.Failure, message):
                storekeeper.sign()
        token.assert_not_called()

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

    def test_the_bucket_and_region_of_each_s3_call(self):
        self.built()
        calls = []

        def run(arguments, **_):
            if arguments[0] == "jarsigner":
                with open(arguments[arguments.index("-signedjar") + 1], "wb") as handle:
                    handle.write(b"signed")
            else:
                calls.append(arguments)
                if arguments[2] == "get-object":
                    with open(arguments[arguments.index("--region") - 1], "w") as handle:
                        json.dump({"keystore": "", "store_password": "s",
                                   "key_password": "k", "key_alias": "a"}, handle)
            return mock.Mock(returncode=0)

        claims = base64.urlsafe_b64encode(b'{"sub": "subject"}').decode()
        with mock.patch.object(storekeeper, "oidc_token", return_value=f"h.{claims}.s"), \
                mock.patch.object(storekeeper.subprocess, "run", run), \
                mock.patch.object(storekeeper, "summary"), \
                mock.patch.dict(os.environ, {"GITHUB_SHA": "0" * 40, "GITHUB_RUN_ID": "1"}):
            storekeeper.sign()

        def option(arguments, name):
            return arguments[arguments.index(name) + 1]

        self.assertEqual([
            ("get-object", "mkmba-storekeeper-keys-apse2", "ap-southeast-2",
             "subject/one/00000000-0000-4000-8000-000000000000.json"),
            ("put-object", "mkmba-storekeeper-mobile-builds-use2", "us-east-2",
             "subject/one/41201/bundle.aab"),
            ("put-object", "mkmba-storekeeper-mobile-builds-use2", "us-east-2",
             "subject/one/41201/record.json"),
        ], [(a[2], option(a, "--bucket"), option(a, "--region"), option(a, "--key"))
            for a in calls])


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

    def error(self, status):
        return urllib.error.HTTPError("u", status, "", {}, io.BytesIO(b"why"))

    def test_retries_with_a_new_token_while_unreachable(self):
        answer = io.BytesIO(b'{"failed": false}')
        self.assertEqual(({"failed": False}, 2), self.call(self.error(503), answer))
        message, tries = self.call(urllib.error.URLError("down"), self.error(503))
        self.assertEqual(2, tries)
        self.assertIn("could not be reached", message)

    def test_no_token_leaves_for_another_address(self):
        for url in ("https://example.org", "http://storekeeper.example.ts.net",
                    "https://storekeeper.example.ts.net.example.org"):
            message, tries = self.call(url=url)
            self.assertEqual(0, tries)
            self.assertIn("STOREKEEPER_URL", message)

    def test_a_refusal_is_not_retried(self):
        message, tries = self.call(self.error(403))
        self.assertEqual(1, tries)
        self.assertIn("refused the call: HTTP 403", message)


class ResultsTest(unittest.TestCase):
    def test_results(self):
        apps = [{"name": n, "upload_key_version": k} for n, k in
                (("signed", "v"), ("unsigned", "v"), ("built", ""), ("lost", ""))]
        states = {
            "signed": {"result": "signed", "version_code": 101},
            "unsigned": {"result": "built", "version_code": 101},
            "built": {"result": "built"},
        }
        self.assertEqual([
            {"name": "signed", "result": "signed", "version_code": 101},
            {"name": "unsigned", "result": "failed"},
            {"name": "built", "result": "built"},
            {"name": "lost", "result": "failed"},
        ], storekeeper.results(apps, states))


if __name__ == "__main__":
    unittest.main()
