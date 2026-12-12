import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_contributions

from a1risk import github, public_data
from a1risk.contributions import exclude, local_rows, prepare
from a1risk.dashboard import rid


class GitHub:
    def __init__(self, login="tester"):
        self.identity = (login, 1234)
        self.mine = "/repos/" + login + "/" + github.NAME
        self.up = "/repos/" + github.REPO
        self.fork = self.branch = self.pr = self.diff = None
        self.writes = []

    def __call__(self, method, path, payload=None):
        if method != "GET":
            self.writes.append((method, path, payload))
        if path == "/user":
            return {"login": self.identity[0], "id": self.identity[1]}
        if path == self.up:
            return {"id": github.UPSTREAM_ID, "default_branch": "main", "private": False}
        if path.startswith(self.up + "/pulls?"):
            return [self.pr] if self.pr else []
        if path == self.up + "/forks":
            self.fork = {
                "fork": True,
                "source": {"id": github.UPSTREAM_ID},
                "owner": {"login": self.identity[0]},
            }
            return self.fork
        if path == self.mine and self.fork:
            return self.fork
        if method == "GET" and "/contents/" in path or path == self.mine:
            raise github.ApiError(404)
        if path.endswith("/heads/main"):
            return {"object": {"sha": "0" * 40}}
        if path == self.mine + "/git/refs":
            self.branch = payload["ref"][11:]
            return {}
        if path.startswith(self.mine + "/git/ref/heads/"):
            if self.branch:
                return {"ref": self.branch}
            raise github.ApiError(404)
        if method == "PUT" and path.startswith(self.mine + "/contents/"):
            assert self.branch == payload["branch"] and self.branch != "main"
            raw = base64.b64decode(payload["content"])
            blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            name = path.split("/contents/")[1]
            self.packet = public_data.decode(name, raw)
            self.diff = {"ahead_by": 1, "files": [{"filename": name, "status": "added", "sha": blob}]}
            return {}
        if path.startswith(self.up + "/compare/"):
            return self.diff or {"ahead_by": 0, "files": []}
        if path == self.up + "/pulls":
            self.pr = {"number": 42, "state": "open"}
            return self.pr
        raise AssertionError((method, path))


class PublicDataTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_contributions.ContributionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.mark()
        self.store = fixture.sender
        self.packet = github.preview(self.store)
        self.api = GitHub()

    def test_fork_retries_at_each_remote_write_and_does_not_resubmit(self):
        for stop in ("/forks", "/git/refs", "/contents/", "/pulls"):
            api = GitHub()

            def disconnect(method, path, payload=None, api=api, stop=stop):
                result = api(method, path, payload)
                if method != "GET" and stop in path:
                    raise TimeoutError()
                return result

            with self.assertRaises(TimeoutError):
                github.submit(self.packet, api.identity, disconnect)
            with patch("a1risk.github.time.sleep"):
                self.assertTrue(github.submit(self.packet, api.identity, api).endswith("/pull/42"))
            self.assertEqual(api.packet, self.packet)
            self.assertEqual(len(api.writes), 4)
            self.assertTrue(api.writes[2][2]["author"]["email"].endswith("@users.noreply.github.com"))
            self.assertEqual(api.writes[-1][2]["head"], "tester:" + api.branch)
            github.submit(self.packet, api.identity, api)
            self.assertEqual(len(api.writes), 4)

    def test_owner_never_writes_main_and_receipt_tracks_withdrawal(self):
        api = GitHub("Icather")
        github.publish(self.store, None, self.packet, api.identity, api)
        self.assertEqual(len(api.writes), 3)
        self.assertEqual(api.writes[-1][2]["head"], api.branch)
        self.assertIsNone(github.preview(self.store))
        exclude(self.store, "private-address", 1, True)
        row = github.preview(self.store)["records"][0]
        self.assertIsNone(row["data"])
        self.assertEqual(row["rev"], 2)

    def test_no_private_tombstone_or_unreviewed_rows(self):
        self.fixture.add_attempt(2, "d")
        self.assertEqual(prepare(self.store), self.packet)
        exclude(self.store, "private-address", 1, True)
        self.assertIsNone(github.preview(self.store))
        self.assertIsNone(prepare(self.store)["records"][0]["data"])

    def test_scope_stale_preview_identity_collision(self):
        api = self.api
        self.fixture.add_attempt(2, "d")
        self.fixture.mark("visible_failure", 2)
        row = next(r for r in local_rows(self.store) if r["run"] == 1)
        self.assertEqual(github.preview(self.store, rid(row)), self.packet)
        with self.assertRaises(ValueError):
            github.publish(self.store, None, self.packet, api.identity, api)
        with self.assertRaises(ValueError):
            github.submit(self.packet, ("another", 1234), api)
        api.fork = {"fork": False}
        with self.assertRaises(ValueError):
            github.submit(self.packet, api.identity, api)
        self.assertFalse(api.writes)
        api = GitHub("Icather")
        api.branch = "occupied"
        api.diff = {"ahead_by": 2, "files": []}
        with self.assertRaises(ValueError):
            github.submit(self.packet, api.identity, api)
        self.assertFalse(api.writes)

    def test_prompt_and_canonical_bytes(self):
        path, raw = public_data.encode(self.packet)
        self.assertNotIn(b"private", raw)
        prompt = github.instructions(self.packet)
        self.assertIn(path, prompt)
        self.assertTrue(prompt.endswith(raw.decode()))
        self.assertNotIn(raw.decode(), github.instructions())
        for wrong in (raw + b"\n", raw.replace(b'"target":0', b'"target":1')):
            with self.assertRaises(ValueError):
                public_data.decode(path, wrong)
        with self.assertRaises(ValueError):
            public_data.decode(path.replace("json", "txt"), raw)
        with patch.object(
            os, "environ", {"GH_TOKEN": "secret", "GITHUB_TOKEN": "secret", "GH_HOST": "wrong"}
        ):
            self.assertFalse({"GH_TOKEN", "GITHUB_TOKEN", "GH_HOST"} & github.environment().keys())

    def test_large_prompt_does_not_embed_data(self):
        for i in range(2, 65):
            self.fixture.add_attempt(i, "d")
            self.fixture.mark(run=i)
        batch = github.preview(self.store)
        prompt = github.instructions(batch)
        self.assertIn(".a1data", prompt)
        self.assertNotIn(batch["signature"], prompt)

    def test_review_from_git_and_latest_revision_export(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(root),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=demo@example.com",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ]
            )

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "empty")
        base = git("rev-parse", "HEAD").decode().strip()

        def write(bundle):
            path, raw = public_data.encode(bundle)
            p = root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            git("add", path)
            git("commit", "-qm", "signed addition")

        write(self.packet)
        self.assertEqual(public_data.review(base, root), self.packet)
        with self.assertRaises(ValueError):
            public_data.collect(root, self.packet)
        public_data.collect(root, export=root / "one.jsonl")
        self.assertEqual(json.loads((root / "one.jsonl").read_text())["target"], 0)
        exclude(self.store, "private-address", 1, True)
        write(prepare(self.store))
        self.assertEqual(public_data.collect(root, export=root / "none.jsonl"), 2)
        self.assertFalse((root / "none.jsonl").read_bytes())
        with self.assertRaises(ValueError):
            public_data.review(base, root)
