"""The advisory fix: runs the workflow's own steps, taken from its YAML, against a stubbed mix and gh.

What must hold: an audit that couldn't look fails; nothing flagged, or nothing fixed yet, proposes
nothing; a fix passes on the new lock file; and the proposal carries only mix.lock, once.
"""
import base64, json, os, subprocess, tempfile, unittest
import yaml

with open(os.path.join(os.path.dirname(__file__), "../.github/workflows/aws-advisory-fix.yml")) as f:
    FLOW = yaml.safe_load(f)


def script(job, name):
    return next(s["run"] for s in FLOW["jobs"][job]["steps"] if s.get("name") == name)


LOOK = script("look", "Audit, and update what's flagged")
PROPOSE = script("propose", "Commit mix.lock to a branch and open the pull request")
CLEAN = "No retired or security advisory packages found\n"
FLAGGED = """Advisories:
  postgrex 0.23.0 - EEF-CVE-2026-151446 (HIGH)
    aka: CVE-2026-151446
  postgrex 0.23.0 - EEF-CVE-2026-139965 (LOW)

Found packages with security advisories
"""
LOCK = '%%{\n  "jason": {:hex, :jason, "1.4.4", "aa", [:mix], [], "hexpm", "bb"},\n  "postgrex": {:hex, :postgrex, "%s", "cc", [:mix], [], "hexpm", "dd"},\n}\n'

MIX = r"""#!/bin/bash
case "$1" in
  deps.get) exit "${GET_EXIT:-0}" ;;
  deps.update) shift; echo "$*" > "$STATE/updated"; [ -z "${NEW_LOCK:-}" ] || cp "$NEW_LOCK" mix.lock ;;
  # Like the real one: exits 1 when it finds something.
  hex.audit)
    f="$STATE/before"; [ ! -e "$STATE/updated" ] || f="$STATE/after"
    cat "$f"; ! grep -q '^Found' "$f" ;;
esac
"""
GH = r"""#!/bin/bash
echo "$*" >> "$STATE/gh"
case "$1 $2" in
  "pr list") case "$*" in *"--state all"*) cat "$STATE/seen" 2>/dev/null ;; *) cat "$STATE/older" 2>/dev/null ;; esac; exit 0 ;;
  "pr create") cat body.md > "$STATE/body"; echo https://example.test/pull/9 ;;
  "api -X") cp commit.json "$STATE/commit" ;;
esac
"""


class Steps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work, self.state, bin_ = (os.path.join(self.tmp.name, d) for d in ("work", "state", "bin"))
        for d in (self.work, self.state, bin_):
            os.mkdir(d)
        tools = {"mix": MIX, "gh": GH}
        for name, text in tools.items():
            self.write(os.path.join(bin_, name), text)
            os.chmod(os.path.join(bin_, name), 0o755)
        self.write(os.path.join(self.work, "mix.lock"), LOCK % "0.23.0")
        for c in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
            subprocess.run(["git", *c], cwd=self.work, check=True)
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "STATE": self.state,
                    "GITHUB_OUTPUT": os.path.join(self.state, "output"), "GITHUB_REPOSITORY": "o/r",
                    "GITHUB_SERVER_URL": "https://github.test", "GITHUB_RUN_ID": "1"}

    def write(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def read(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return ""
        with open(path) as f:
            return f.read()

    def look(self, before, after=CLEAN, new="0.23.1", **env):
        self.write(os.path.join(self.state, "before"), before)
        self.write(os.path.join(self.state, "after"), after)
        if new:
            env["NEW_LOCK"] = os.path.join(self.state, "new.lock")
            self.write(env["NEW_LOCK"], LOCK % new)
        return subprocess.run(["bash", "-e", "-c", LOOK], cwd=self.work, env={**self.env, **env}, capture_output=True, text=True)

    def propose(self, new="0.23.1"):
        os.mkdir(os.path.join(self.work, "proposed"))
        self.write(os.path.join(self.work, "proposed/mix.lock"), LOCK % new)
        self.write(os.path.join(self.work, "proposed/before.txt"), FLAGGED)
        return subprocess.run(["bash", "-e", "-c", PROPOSE], cwd=self.work, env=self.env, capture_output=True, text=True)

    def test_nothing_flagged_changes_nothing(self):
        self.assertEqual(self.look(CLEAN).returncode, 0)
        self.assertEqual(self.read("output"), "changed=false\n")
        self.assertEqual(self.read("updated"), "")

    def test_an_audit_that_could_not_look_fails(self):
        for text in ("", "** (Mix) could not reach hex.pm\n"):
            self.assertNotEqual(self.look(text).returncode, 0, text)
            self.assertNotIn("changed=true", self.read("output"))

    def test_libraries_that_cannot_be_fetched_fail(self):
        self.assertNotEqual(self.look(CLEAN, GET_EXIT="1").returncode, 0)

    def test_updates_only_the_flagged_library_and_passes_on_the_lock(self):
        r = self.look("\x1b[31m" + FLAGGED)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("updated"), "postgrex\n")
        self.assertEqual(self.read("output"), "changed=true\n")
        self.assertIn("0.23.1", self.read("../work/out/mix.lock"))

    def test_no_fixed_version_yet_proposes_nothing(self):
        self.assertEqual(self.look(FLAGGED, FLAGGED, new=None).returncode, 0)
        self.assertEqual(self.read("output"), "changed=false\n")

    def test_an_update_that_clears_nothing_proposes_nothing(self):
        self.assertEqual(self.look(FLAGGED, FLAGGED.replace("0.23.0", "0.23.1")).returncode, 0)
        self.assertEqual(self.read("output"), "changed=false\n")

    def test_a_second_audit_that_could_not_look_fails(self):
        self.assertNotEqual(self.look(FLAGGED, "** (Mix) offline\n").returncode, 0)

    def test_proposes_mix_lock_alone(self):
        r = self.propose()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        commit = json.loads(self.read("commit"))
        self.assertEqual(commit["message"], "Security update: postgrex 0.23.1")
        self.assertTrue(commit["branch"].startswith("advisories/"))
        self.assertIn("`postgrex` 0.23.0 → 0.23.1", self.read("body"))
        self.assertIn("EEF-CVE-2026-151446", self.read("body"))
        self.assertNotIn("jason", self.read("body"))
        self.assertEqual(base64.b64decode(commit["content"]).decode(), LOCK % "0.23.1")
        puts = [l for l in self.read("gh").splitlines() if "-X PUT" in l]
        self.assertEqual(len(puts), 1)
        self.assertIn("contents/mix.lock", puts[0])

    def test_the_same_fix_is_never_opened_twice(self):
        self.write(os.path.join(self.state, "seen"), "7\n")
        self.assertEqual(self.propose().returncode, 0)
        self.assertNotIn("pr create", self.read("gh"))

    def test_an_older_proposal_is_closed(self):
        self.write(os.path.join(self.state, "older"), "5\n")
        self.assertEqual(self.propose().returncode, 0)
        self.assertIn("pr close 5", self.read("gh"))

    def test_main_already_fixed_opens_nothing(self):
        self.assertEqual(self.propose(new="0.23.0").returncode, 0)
        self.assertEqual(self.read("gh"), "")

    def test_the_job_that_runs_library_code_gets_no_secret(self):
        self.assertNotIn("secrets.", json.dumps(FLOW["jobs"]["look"]))
        self.assertNotIn("environment", FLOW["jobs"]["look"])


if __name__ == "__main__":
    unittest.main()
