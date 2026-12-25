"""The engineer, and what it is told: the workflows' own steps and tools/engineer-*, run for real
against throwaway repositories and stubbed gh, aws, curl and docker.

What must hold: a scan refusal names the package; a toolchain issue carries both digests or isn't
filed; the model never shares a job with the App token; and nothing it writes reaches the workflows.
"""
import json, os, subprocess, tempfile, unittest
import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
D1, D2 = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def flow(name):
    with open(f"{ROOT}/.github/workflows/{name}") as f:
        return yaml.safe_load(f)


def script(wf, job, name):
    return next(s["run"] for s in flow(wf)["jobs"][job]["steps"] if s.get("name") == name)


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.bin = f"{self.dir}/bin"
        os.mkdir(self.bin)

    def stub(self, name, body):
        with open(f"{self.bin}/{name}", "w") as f:
            f.write("#!/bin/bash\n" + body)
        os.chmod(f"{self.bin}/{name}", 0o755)

    def write(self, path, text):
        p = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def read(self, path):
        with open(os.path.join(self.dir, path)) as f:
            return f.read()

    def run_(self, cmd, cwd=None, **env):
        return subprocess.run(cmd, cwd=cwd or self.dir, capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", **env})


def finding(sev, cve, pkg):
    return {"severity": sev, "name": cve, "uri": f"https://tracker/{cve}",
            "attributes": [{"key": "package_version", "value": "1.0"}, {"key": "package_name", "value": pkg}]}


class Scan(Case):
    def scan(self, findings, findings_exit=0):
        counts = {}
        for f in findings:
            counts[f["severity"]] = counts.get(f["severity"], 0) + 1
        self.write("counts", json.dumps(counts or None))
        self.write("findings", json.dumps(findings))
        self.stub("aws", f"""case "$*" in
  *imageScanStatus*) echo COMPLETE ;;
  *findingSeverityCounts*) cat {self.dir}/counts ;;
  *imageScanFindings.findings*) [ {findings_exit} = 0 ] || exit 1; cat {self.dir}/findings ;;
esac""")
        return self.run_(["bash", "-eo", "pipefail", "-c", script("aws-ecs-deploy.yml", "deploy", "Refuse vulnerabilities at or above max-severity")],
                         APP="x", TAG="t", MAX_SEVERITY="CRITICAL")

    def test_a_refusal_names_what_blocked_it_and_only_that(self):
        r = self.scan([finding("HIGH", "CVE-1", "zlib"), finding("CRITICAL", "CVE-2", "perl")])
        self.assertEqual(r.returncode, 1)
        self.assertIn("CRITICAL CVE-2 in package perl 1.0 https://tracker/CVE-2", r.stdout)
        self.assertNotIn("CVE-1", r.stdout)
        self.assertIn("has 1 vulnerabilities at CRITICAL", r.stdout)
        self.assertIn("CVE-2", self.read("blocking.txt"))

    def test_nothing_blocking_passes_and_leaves_no_note(self):
        for found in ([], [finding("HIGH", "CVE-1", "zlib")]):
            self.assertEqual(self.scan(found).returncode, 0)
            self.assertFalse(os.path.exists(f"{self.dir}/blocking.txt"))

    def test_unreadable_findings_still_refuse(self):
        r = self.scan([finding("CRITICAL", "CVE-2", "perl")], findings_exit=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn("could not be read", r.stdout)

    def test_the_incident_carries_the_names(self):
        self.stub("git", "echo abc1234")
        self.stub("gh", f"""case "$*" in
  "issue list"*) ;; "issue create"*) printf '%s\\n' "$@" > {self.dir}/issue; echo url ;; esac""")
        self.stub("aws", "exit 0")
        self.write("blocking.txt", "CRITICAL CVE-2 in package perl 1.0\n")
        r = self.run_(["bash", "-eo", "pipefail", "-c", script("aws-ecs-deploy.yml", "deploy", "Incident")],
                      GITHUB_SERVER_URL="https://g", GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="7", APP="x", APP_URL="https://x", ALERTS="t")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("- CRITICAL CVE-2 in package perl", self.read("issue"))
        self.assertIn("https://g/o/r/actions/runs/7", self.read("issue"))


class Toolchain(Case):
    def check(self, docker):
        self.write("Dockerfile", "ARG ELIXIR_VERSION=1.20.5\nARG OTP_VERSION=29.2\nARG DEBIAN_VERSION=trixie-20261123-slim\n")
        self.stub("curl", """echo '{"results":[{"name":"1.20.5-erlang-29.2.1-debian-trixie-20261218-slim"}],"next":null}'""")
        self.stub("docker", docker)
        self.stub("gh", f"""case "$*" in
  "issue list"*) echo 0 ;; "issue create"*) printf '%s\\n' "$@" > {self.dir}/issue ;; esac""")
        return self.run_(["bash", "-eo", "pipefail", "-c", script("aws-toolchain-check.yml", "toolchain", "Compare the Dockerfile's versions with what's published")],
                         DOCKERFILE="Dockerfile", LABEL="engineer")

    def test_the_issue_gives_both_digests(self):
        r = self.check(f"""case "$*" in
  *hexpm/elixir:1.20.5-erlang-29.2.1-debian-trixie-20261218-slim*) echo {D1} ;;
  *library/debian:trixie-20261218-slim*) echo {D2} ;; *) exit 1 ;; esac""")
        self.assertEqual(r.returncode, 0, r.stderr)
        issue = self.read("issue")
        self.assertIn(f"builder, hexpm/elixir:1.20.5-erlang-29.2.1-debian-trixie-20261218-slim: `{D1}`", issue)
        self.assertIn(f"runner, debian:trixie-20261218-slim: `{D2}`", issue)

    def test_no_digest_or_a_strange_one_files_nothing(self):
        for docker in ("exit 1", "echo nonsense", f'case "$*" in *hexpm*) echo {D1} ;; *) exit 1 ;; esac'):
            r = self.check(docker)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("::warning::Couldn't read the new images' digests", r.stdout)
            self.assertFalse(os.path.exists(f"{self.dir}/issue"))


class Scripts(Case):
    def setUp(self):
        super().setUp()
        self.remote, self.work, self.out = (f"{self.dir}/{d}" for d in ("remote/o/r", "work", "output"))
        for d in (self.remote, self.work, self.out):
            os.makedirs(d)
        self.git(self.remote, "init", "-q", "--bare")
        self.git(self.remote, "--git-dir=.", "config", "uploadpack.allowAnySHA1InWant", "true")
        self.git(self.work, "init", "-q", "-b", "main")
        self.git(self.work, "remote", "add", "origin", self.remote)
        self.write("work/lib/a.ex", "old\n")
        self.base = self.commit()
        self.git(self.work, "push", "-q", "origin", "main")
        self.stub("gh", f'echo "$*" >> {self.dir}/gh.log\n')

    def git(self, cwd, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-qm", "x")
        return self.git(self.work, "rev-parse", "HEAD")

    def ship(self):
        self.git(self.work, "add", "-A")
        self.write("output/changes.patch", self.git(self.work, "diff", "--cached", "--binary", "--full-index", "--no-renames", self.base) + "\n")
        r = self.run_(["sh", f"{ROOT}/tools/engineer-ship"], GH_TOKEN="s", GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="1",
                      GITHUB_SERVER_URL=f"file://{self.dir}/remote", RUNNER_TEMP=self.dir, OUTPUT=self.out,
                      BRANCH="engineer/issue-1", BASE=self.base, TITLE="Fix it", ISSUE="1", BOT="bot")
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.git(self.remote, "--git-dir=.", "branch", "--list", "engineer/*"), self.read("gh.log")

    def test_an_ordinary_change_is_pushed(self):
        self.write("work/lib/a.ex", "new\n")
        pushed, log = self.ship()
        self.assertTrue(pushed)
        self.assertIn("pr create -R o/r --base main", log)

    def test_workflows_scripts_and_links_are_refused(self):
        for path in (".github/workflows/ci.yml", "bin/deploy", "lib/link"):
            self.git(self.work, "reset", "-q", "--hard", self.base)
            self.write("work/lib/a.ex", "new\n")
            if path == "lib/link":
                os.symlink("/etc/passwd", f"{self.work}/{path}")
            else:
                self.write(f"work/{path}", "x\n")
            pushed, log = self.ship()
            self.assertFalse(pushed, path)
            self.assertIn("needs-bryan", log)

    def test_a_handoff_wins_over_a_patch(self):
        self.write("work/lib/a.ex", "new\n")
        self.write("output/handoff.md", "needs infra\n")
        pushed, log = self.ship()
        self.assertFalse(pushed)
        self.assertIn("needs infra", log)

    def task(self, served="other", **env):
        self.stub("curl", f'echo "$*" >> {self.dir}/curl.log; echo "{served}"')
        self.stub("gh", """case "$*" in
  *"pr list"*) echo 0 ;; *"issue list"*) echo 9 ;; *--log-failed*) echo "What blocked it: perl" ;; esac""")
        out = f"{self.dir}/outputs"
        open(out, "w").close()
        r = self.run_(["sh", f"{ROOT}/tools/engineer-task"], cwd=self.work, GH_TOKEN="s", GITHUB_REPOSITORY="o/r",
                      GITHUB_SERVER_URL="https://g", GITHUB_RUN_ID="1", GITHUB_OUTPUT=out, BOT="bot", EVENT="workflow_run",
                      RUN_NAME="Deploy", RUN_ID="77", RUN_URL="u", RUN_SHA="abc", RUN_BRANCH="main", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return dict(line.split("=", 1) for line in self.read("outputs").splitlines())

    def test_a_failed_deploy_brings_its_log_and_its_incident(self):
        out = self.task(APP_URL="https://app.test")
        self.assertEqual((out["go"], out["issue"], out["base"]), ("true", "9", self.base))
        with open("/tmp/task.md") as f:
            self.assertIn("What blocked it: perl", f.read())
        self.assertIn("https://app.test/version", self.read("curl.log"))

    def test_a_failed_deploy_that_is_serving_anyway_needs_nothing(self):
        self.assertEqual(self.task(served="commit abc", APP_URL="https://app.test"), {"go": "false"})


class Isolation(unittest.TestCase):
    jobs = flow("aws-engineer.yml")["jobs"]

    def test_the_model_never_shares_a_job_with_the_app_token(self):
        for name, job in self.jobs.items():
            text = json.dumps(job)
            self.assertEqual("claude-code-action" in text, name == "work", name)
            self.assertEqual("ENGINEER_APP_KEY" in text, name != "work", name)
        self.assertEqual(self.jobs["work"]["permissions"], {"contents": "read"})
        self.assertEqual(flow("aws-engineer.yml")["permissions"], {})

    def test_the_scripts_come_from_this_repository_at_this_commit(self):
        for name in ("choose", "ship"):
            tools = [s["with"] for s in self.jobs[name]["steps"] if s.get("with", {}).get("sparse-checkout") == "tools"]
            self.assertEqual([(t["repository"], t["ref"]) for t in tools], [("${{ job.workflow_repository }}", "${{ job.workflow_sha }}")])
            runs = [s["run"] for s in self.jobs[name]["steps"] if "run" in s]
            self.assertEqual([r.split("/")[-1] for r in runs], [{"choose": "engineer-task", "ship": "engineer-ship"}[name]])

    def test_the_prompt_carries_no_outside_text_and_our_own_app_is_not_refused(self):
        w = next(s["with"] for s in self.jobs["work"]["steps"] if s.get("id") == "claude")
        self.assertNotIn("${{", w["prompt"])
        self.assertEqual(w["allowed_bots"], "dependabot,cobenian-app-engineer")

    def test_a_fork_starts_nothing_and_it_is_off_unless_enabled(self):
        cond = self.jobs["choose"]["if"]
        self.assertIn("head_repository.full_name == github.repository", cond)
        self.assertTrue(cond.startswith("vars.ENGINEER_ENABLED == 'true' &&"))


if __name__ == "__main__":
    unittest.main()
