import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from a1risk import github, originals_github

BATCH = "a" * 64
AUTHOR = "b" * 64
BASE = "0" * 40
BASE_TREE = "1" * 40
COMMIT = "2" * 40
NEW_TREE = "3" * 40
DATASET_TREE = "4" * 40
ORIGINALS_TREE = "5" * 40
BATCH_TREE = "6" * 40


def mock_verify(raw):
    packet = json.loads(raw)
    if packet.pop("signed") != "valid":
        raise ValueError("invalid signature")
    return packet


class GitHub:
    def __init__(self, login="tester", channel="originals", batch=BATCH):
        self.channel, self.batch = channel, batch
        self.identity = (login, 1234)
        self.up = "/repos/" + github.REPO
        self.mine = "/repos/" + login + "/" + github.NAME
        self.branch = self.pr = None
        self.writes = []
        self.blobs = {}
        self.entries = []
        self.fork = {"fork": True, "source": {"id": github.UPSTREAM_ID}, "private": False, "owner": {"login": login}}
        self.extra_changes = []
        self.prefix = f"dataset/{channel}/{batch}/"
        self.signer = {"name": login, "email": f"1234+{login}@users.noreply.github.com"}

    def __call__(self, method, path, payload=None):
        if method != "GET":
            self.writes.append((method, path, payload))
        if path == "/user":
            return {"login": self.identity[0], "id": self.identity[1]}
        if path == self.up:
            return {"id": github.UPSTREAM_ID, "default_branch": "main", "private": False}
        if path == self.mine:
            return self.fork
        if path.startswith(self.up + "/pulls?"):
            return [self.pr] if self.pr else []
        if path == self.up + "/git/ref/heads/main":
            return {"object": {"sha": BASE}}
        if path.startswith(self.up + "/contents/"):
            raise github.ApiError(404)
        if path == self.up + "/git/commits/" + BASE:
            return {"tree": {"sha": BASE_TREE}}
        if path.startswith(self.mine + f"/git/ref/heads/a1-{self.channel}-"):
            if self.branch:
                return {"object": {"sha": COMMIT}}
            raise github.ApiError(404)
        if path == self.mine + "/git/blobs":
            assert payload["encoding"] == "base64"
            raw = base64.b64decode(payload["content"], validate=True)
            sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            self.blobs[sha] = raw
            return {"sha": sha}
        if path.startswith(self.mine + "/git/blobs/"):
            sha = path.rsplit("/", 1)[1]
            raw = self.blobs[sha]
            return {"sha": sha, "size": len(raw), "encoding": "base64", "content": base64.encodebytes(raw).decode()}
        if path == self.mine + "/git/trees":
            assert payload["base_tree"] == BASE_TREE
            self.entries = list(payload["tree"])
            assert all(entry["path"].startswith(self.prefix) for entry in self.entries)
            return {"sha": NEW_TREE}
        if path == self.mine + "/git/commits":
            assert payload["tree"] == NEW_TREE and payload["parents"] == [BASE]
            assert payload["author"] == payload["committer"] == self.signer
            return {"sha": COMMIT}
        if path == self.mine + "/git/refs":
            assert payload["sha"] == COMMIT
            assert payload["ref"] == f"refs/heads/a1-{self.channel}-" + self.batch[:24]
            assert not self.branch
            self.branch = payload["ref"].removeprefix("refs/heads/")
            return {"ref": payload["ref"]}
        if path.startswith(self.up + "/compare/"):
            assert self.branch
            assert path == self.up + "/compare/" + BASE + "..." + (
                self.branch if self.identity[0].lower() == github.OWNER.lower() else self.identity[0] + ":" + self.branch
            )
            return {
                "ahead_by": 1,
                "commits": [{"sha": COMMIT, "parents": [{"sha": BASE}], "commit": {"tree": {"sha": NEW_TREE}}}],
                "merge_base_commit": {"sha": BASE},
                "files": [{"filename": entry["path"], "sha": entry["sha"], "status": "added"} for entry in self.entries] + self.extra_changes,
            }
        if path.startswith(self.mine + "/git/trees/"):
            tree = path.rsplit("/", 1)[1]
            nodes = {
                NEW_TREE: [{"path": "dataset", "type": "tree", "mode": "040000", "sha": DATASET_TREE}],
                DATASET_TREE: [{"path": self.channel, "type": "tree", "mode": "040000", "sha": ORIGINALS_TREE}],
                ORIGINALS_TREE: [{"path": self.batch, "type": "tree", "mode": "040000", "sha": BATCH_TREE}],
                BATCH_TREE: [dict(entry, path=entry["path"].removeprefix(self.prefix)) for entry in self.entries],
            }[tree]
            return {"tree": nodes, "truncated": False}
        if path == self.up + "/pulls":
            assert payload["head"] in (self.branch, self.identity[0] + ":" + self.branch)
            assert payload["base"] == "main"
            self.pr = {
                "number": 42, "head": {"ref": self.branch, "sha": COMMIT, "repo": {"full_name": self.mine.removeprefix("/repos/")}},
                "base": {"ref": "main", "repo": {"id": github.UPSTREAM_ID}}, "state": "open",
            }
            return self.pr
        raise AssertionError((method, path))


class OriginalsGithubTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        verifier = patch("a1risk.originals.verify_manifest", side_effect=mock_verify)
        verifier.start()
        self.addCleanup(verifier.stop)
        self.write_batch(b"x" * 20)
        self.api = GitHub()

    def write_batch(self, part, author=AUTHOR, signature="valid"):
        self.directory.joinpath("000001.bin").write_bytes(part)
        manifest = {"batch": BATCH, "author": author, "parts": [{"name": "000001.bin", "size": len(part), "sha256": hashlib.sha256(part).hexdigest()}], "signed": signature}
        self.directory.joinpath("manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def submit(self, api=None):
        return originals_github.submit(self.directory, BATCH, self.api.identity, api or self.api)

    def test_atomic_ref_and_retry_with_changed_ciphertext(self):
        self.assertEqual(self.submit(), github.WEB + "/pull/42")
        self.assertEqual([path.rsplit("/", 1)[1] for _, path, _ in self.api.writes], ["blobs", "blobs", "trees", "commits", "refs", "pulls"])
        self.write_batch(b"y" * 20)
        self.assertEqual(self.submit(), github.WEB + "/pull/42")
        self.assertEqual(len(self.api.writes), 6)

    def test_recover_after_ref_creation_lost_response(self):
        def disconnect(method, path, payload=None):
            result = self.api(method, path, payload)
            if method == "POST" and path.endswith("/git/refs"):
                raise TimeoutError()
            return result

        with self.assertRaises(TimeoutError):
            self.submit(disconnect)
        self.assertEqual(len(self.api.writes), 5)
        self.write_batch(b"z" * 20)
        self.assertEqual(self.submit(), github.WEB + "/pull/42")
        self.assertEqual(len(self.api.writes), 6)

    def test_recover_after_pr_creation_lost_response(self):
        def disconnect(method, path, payload=None):
            result = self.api(method, path, payload)
            if method == "POST" and path.endswith("/pulls"):
                raise TimeoutError()
            return result

        with self.assertRaises(TimeoutError):
            self.submit(disconnect)
        self.write_batch(b"z" * 20)
        self.assertEqual(self.submit(), github.WEB + "/pull/42")
        self.assertEqual(len(self.api.writes), 6)

    def test_branch_with_other_change_is_rejected_without_write(self):
        self.submit()
        self.api.extra_changes = [{"filename": "README.md", "sha": COMMIT, "status": "modified"}]
        with self.assertRaises(ValueError):
            self.submit()
        self.assertEqual(len(self.api.writes), 6)

    def test_different_author_or_corrupt_remote_blob_is_rejected(self):
        self.submit()
        self.write_batch(b"y" * 20, author="c" * 64)
        with self.assertRaises(ValueError):
            self.submit()
        self.write_batch(b"y" * 20)
        part = next(entry for entry in self.api.entries if entry["path"].endswith(".bin"))
        self.api.blobs[part["sha"]] = b"z" * 20
        with self.assertRaises(ValueError):
            self.submit()
        self.assertEqual(len(self.api.writes), 6)

    def test_invalid_local_files_never_call_api(self):
        stray = self.directory / "other.txt"
        stray.write_text("invalid", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.submit(lambda *_: self.fail("unexpected API request"))
        stray.unlink()
        self.write_batch(b"y" * 20, signature="invalid")
        with self.assertRaises(ValueError):
            self.submit(lambda *_: self.fail("unexpected API request"))

    def test_owner_uses_isolated_branch(self):
        self.api = GitHub(github.OWNER)
        self.assertEqual(self.submit(), github.WEB + "/pull/42")
        self.assertEqual(len(self.api.writes), 6)
        self.assertEqual(self.api.writes[-1][2]["head"], "a1-originals-" + BATCH[:24])

    def test_private_fork_and_identity_mismatch_are_rejected(self):
        self.api.fork["private"] = True
        with self.assertRaises(ValueError):
            self.submit()
        with self.assertRaises(ValueError):
            originals_github.submit(self.directory, BATCH, ("other", 9), self.api)
        self.assertFalse(self.api.writes)


if __name__ == "__main__":
    unittest.main()
