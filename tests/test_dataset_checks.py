import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from a1risk import aggregate, contributions, dataset_checks, originals, public_data


def signed(body, key):
    body["signature"] = key.sign(contributions.canonical(body)).hex()
    return body


class DatasetCheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output([
            "git", "-C", str(self.root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
            "-c", "commit.gpgsign=false", *args,
        ], stderr=subprocess.DEVNULL)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture", "--allow-empty")
        return self.git("rev-parse", "HEAD").decode().strip()

    def write(self, name, raw):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def verify(self, base=None):
        return dataset_checks.review(base or self.base, self.root)

    def statistics(self, number=1, raw=None):
        valid = {"format": aggregate.FORMAT, "rows": [{
            "material": "PLA", "plates": 20, "failed": 6, "contributors": 5,
            "max_contributor_share_percent": 20, "classified_failures": 3,
        }]}
        return self.write(f"dataset/statistics/{number:06d}.json", aggregate._encode(valid) if raw is None else raw)

    def add_delivery(self, folder="training", kind=None, damage=False, extra=False):
        key = Ed25519PrivateKey.generate()
        batch = "a" * 64
        ciphertext = b"fixture ciphertext" * 10
        name = "000001.bin"
        manifest = signed({
            "format": kind or (originals.TRAINING if folder == "training" else originals.FORMAT),
            "recipient": originals.RECIPIENT,
            "author": key.public_key().public_bytes_raw().hex(),
            "batch": batch,
            "wrapped": "ab" * 384,
            "parts": [{"name": name, "size": len(ciphertext), "sha256": hashlib.sha256(ciphertext).hexdigest()}],
        }, key)
        prefix = f"dataset/{folder}/{batch}/"
        self.write(prefix + "manifest.json", contributions.canonical(manifest))
        self.write(prefix + name, ciphertext[::-1] if damage else ciphertext)
        if extra:
            self.write(prefix + "extra.txt", b"unknown")

    def packet(self, key, sample, rev, withdrawal=False):
        data = None if withdrawal else {
            "origin": "human", "target": 0, "reason": None, "toolpath": "a" * 64,
            "recording": "c" * 64, "features": {"printer_model": "Bambu Lab A1", "feature_version": 1,
                                              "layer_count": 10, "max_z_mm": 4, "estimated_grams": 2},
        }
        body = signed({"format": contributions.FORMAT, "author": key.public_key().public_bytes_raw().hex(),
                       "records": [{"sample": sample, "rev": rev, "data": data}]}, key)
        name, raw = public_data.encode(body)
        self.write(name, raw)

    def test_ordinary_code_readme_and_continuous_statistics(self):
        self.write("a1risk/example.py", b"value = 1\n")
        code_base = self.commit()
        self.assertEqual(self.verify(), "other")
        self.write("dataset/README.md", b"documentation\n")
        readme_base = self.commit()
        self.assertEqual(self.verify(code_base), "documentation")
        first = self.statistics()
        first_base = self.commit()
        self.assertEqual(self.verify(readme_base), "statistics")
        self.assertEqual(dataset_checks.check_statistics(self.root), 1)
        self.statistics(2)
        self.statistics(3)
        self.commit()
        self.assertEqual(self.verify(first_base), "statistics")
        self.assertEqual(dataset_checks.check_statistics(self.root), 3)
        first.unlink()
        self.commit()
        with self.assertRaises(ValueError):
            self.verify(first_base)

    def test_statistics_reject_gap_hidden_bytes_sparse_and_executable(self):
        self.statistics(2)
        self.commit()
        with self.assertRaises(ValueError):
            self.verify()
        self.git("reset", "--hard", self.base)
        path = self.statistics()
        raw = path.read_bytes()
        for invalid in (raw + b" ", raw.replace(b'"plates":20', b'"plates":19')):
            path.write_bytes(invalid)
            self.commit()
            with self.assertRaises(ValueError):
                self.verify()
        path.write_bytes(raw)
        self.git("add", str(path))
        self.git("update-index", "--chmod=+x", str(path))
        self.git("commit", "-qm", "executable")
        with self.assertRaises(ValueError):
            self.verify()

    def test_unknown_dataset_path_and_mixed_families_are_denied(self):
        self.write("dataset/rows.jsonl", b"{}\n")
        self.commit()
        with self.assertRaises(ValueError):
            self.verify()
        with self.assertRaises(ValueError):
            dataset_checks.check_main(self.root)
        self.git("reset", "--hard", self.base)
        self.statistics()
        self.add_delivery()
        self.commit()
        with self.assertRaises(ValueError):
            self.verify()
        with self.assertRaises(ValueError):
            dataset_checks.check_main(self.root)

    def test_case_variant_dataset_cannot_bypass_boundary(self):
        self.write("Dataset/rows.jsonl", b"{}\n")
        self.commit()
        with self.assertRaises(ValueError):
            self.verify()

    def test_delivery_kind_integrity_and_independent_branch(self):
        for folder in ("training", "originals"):
            self.add_delivery(folder)
            self.commit()
            self.assertEqual(self.verify(), "delivery-" + folder)
            self.git("reset", "--hard", self.base)
        for kwargs in ({"damage": True}, {"extra": True}, {"kind": originals.FORMAT}):
            self.add_delivery(**kwargs)
            self.commit()
            with self.assertRaises(ValueError):
                self.verify()
            self.git("reset", "--hard", self.base)
        self.add_delivery()
        self.write("README.md", b"unrelated\n")
        self.commit()
        with self.assertRaises(ValueError):
            self.verify()

    def test_withdraw_only_preexisting_sample_with_newer_revision(self):
        key = Ed25519PrivateKey.generate()
        self.packet(key, "a" * 32, 1)
        history = self.commit()
        with self.assertRaises(ValueError):
            self.verify()
        self.packet(key, "a" * 32, 2, withdrawal=True)
        self.commit()
        self.assertEqual(self.verify(history), "withdrawal")
        self.git("reset", "--hard", history)
        self.packet(key, "b" * 32, 2, withdrawal=True)
        self.commit()
        with self.assertRaises(ValueError):
            self.verify(history)
        self.git("reset", "--hard", history)
        self.packet(key, "a" * 32, 1, withdrawal=True)
        self.commit()
        with self.assertRaises(ValueError):
            self.verify(history)

    def test_review_reads_bare_git_objects_without_candidate_checkout(self):
        self.statistics()
        self.commit()
        bare = self.root.parent / "candidate.git"
        self.git("clone", "--bare", str(self.root), str(bare))
        self.assertEqual(dataset_checks.review(self.base, bare), "statistics")


if __name__ == "__main__":
    unittest.main()
