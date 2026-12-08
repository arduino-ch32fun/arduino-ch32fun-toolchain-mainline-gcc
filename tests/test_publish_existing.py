"""Reject untested artifacts and bind publication to the tested commit."""

import copy
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

# Load the workflow helper and publisher without executing their command-line paths.
root = Path(__file__).resolve().parents[1]
modules = {}

for name, relative in (("verify_run", "ci/github/verify-release-run.py"), ("publisher", "ci/publish-release.py")):

    spec = importlib.util.spec_from_file_location(name, root / relative)
    module = importlib.util.module_from_spec(spec)

    spec.loader.exec_module(module)
    modules[name] = module

verify_run = modules["verify_run"]
publisher = modules["publisher"]


class PublishExistingTests(unittest.TestCase):

    def test_requires_complete_tested_run(self):
        # Model a successful manual build whose release job was intentionally skipped.
        commit = "a" * 40
        run = {"path": ".github/workflows/release.yml", "head_repository": {"full_name": "owner/repo"}, "event": "workflow_dispatch", "status": "completed", "conclusion": "success", "head_sha": commit}
        names = ["Build RISC-V libraries once and Linux x64 package"]

        for system in verify_run.SYSTEMS:
            if system != "linux_x86_64":
                names.extend((f"Cross-build {system} on Linux", f"Native test {system}"))

        jobs = [{"name": name, "conclusion": "success", "head_sha": commit} for name in names]
        artifacts = [{"name": f"toolchain-{system}", "id": index, "expired": False} for index, system in enumerate(verify_run.SYSTEMS, 1)]

        # A skipped publishing job must not require rebuilding successful packages.
        jobs.append({"name": "release", "conclusion": "skipped", "head_sha": commit})
        actual_commit, ids = verify_run.validate_run(run, jobs, artifacts, "owner/repo")

        self.assertEqual(actual_commit, commit)
        self.assertEqual(len(ids.split(",")), 7)

        # Reject each unsafe input independently, including tests at another commit.
        cases = [("run", "conclusion", "failure"), ("run", "path", ".github/workflows/other.yml"), ("job", "conclusion", "skipped"), ("job", "head_sha", "b" * 40), ("artifact", "expired", True)]

        for kind, key, value in cases:

            candidate, candidate_jobs, candidate_artifacts = copy.deepcopy((run, jobs, artifacts))
            selected = candidate if kind == "run" else candidate_jobs[0] if kind == "job" else candidate_artifacts[0]
            selected[key] = value

            with self.subTest(kind=kind, key=key), self.assertRaises(ValueError):
                verify_run.validate_run(candidate, candidate_jobs, candidate_artifacts, "owner/repo")

        # Missing or duplicated packages must fail before download and publication.
        for candidate in (artifacts[:-1], artifacts + [artifacts[0]]):
            with self.assertRaises(ValueError):
                verify_run.validate_run(run, jobs, candidate, "owner/repo")

    def test_github_tag_is_bound_to_tested_commit(self):
        # Exercise both new tags and preexisting tags, with no actual API mutations.
        commit = "a" * 40

        for existing in (None, commit, "b" * 40, "annotated"):

            missing = lambda: publisher.urllib.error.HTTPError("https://example.test", 404, "", {}, None)
            responses = [missing(), missing() if existing is None else io.BytesIO(json.dumps({"object": {"type": "tag" if existing == "annotated" else "commit", "sha": "c" * 40 if existing == "annotated" else existing}}).encode())]

            if existing is None:
                responses.append(io.BytesIO(b'{}'))

            # An annotated tag requires another API read before its commit is known.
            if existing == "annotated":
                responses.append(io.BytesIO(json.dumps({"object": {"type": "commit", "sha": commit}}).encode()))

            responses.extend((io.BytesIO(b'{"id": 7}'), io.BytesIO(b'{}')))

            with patch.dict(publisher.os.environ, {"RELEASE_TOKEN": "test"}), patch.object(publisher.urllib.request, "urlopen", side_effect=responses) as api:
                if existing == "b" * 40:
                    with self.assertRaisesRegex(RuntimeError, "different commit"):
                        publisher.publish("github", "https://example.test", "owner/repo", "2026-12-07", [], target=commit)
                else:
                    publisher.publish("github", "https://example.test", "owner/repo", "2026-12-07", [], target=commit)

            # Check the exact endpoint so a nonexistent tag is queried as a ref,
            # not sent to the commits endpoint that caused the real 422 failure.
            self.assertEqual(api.call_args_list[1].args[0].full_url, "https://example.test/repos/owner/repo/git/ref/tags/2026-12-07")

            if existing == "annotated":
                self.assertEqual(api.call_args_list[2].args[0].full_url, "https://example.test/repos/owner/repo/git/tags/" + "c" * 40)

            # A conflicting existing tag must not cause any write request.
            writes = [call.args[0] for call in api.call_args_list if call.args[0].method == "POST"]

            if existing == "b" * 40:
                self.assertEqual(writes, [])
            elif existing is None:
                self.assertEqual(json.loads(writes[0].data), {"ref": "refs/tags/2026-12-07", "sha": commit})

    def test_tag_creation_permission_error_explains_required_token(self):
        # Model the exact failure: missing tag, followed by forbidden creation.
        missing = lambda: publisher.urllib.error.HTTPError("https://example.test", 404, "", {}, None)
        forbidden = publisher.urllib.error.HTTPError("https://example.test", 403, "Forbidden", {}, io.BytesIO(b'{"message":"Resource not accessible by integration"}'))
        responses = [missing(), missing(), forbidden]

        with patch.dict(publisher.os.environ, {"RELEASE_TOKEN": "test-token"}), patch.object(publisher.urllib.request, "urlopen", side_effect=responses) as api:
            with self.assertRaisesRegex(RuntimeError, "Resource not accessible by integration.*RELEASE_PAT.*Workflows: write"):
                publisher.publish("github", "https://example.test", "owner/repo", "2026-12-07", [], target="a" * 40)

        # A denied tag must stop publication before any draft release is created.
        self.assertEqual(len(api.call_args_list), 3)
