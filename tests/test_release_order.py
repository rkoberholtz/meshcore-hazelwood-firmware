"""publish-release.py orders releases by firmware version, so a bridge release published
after a newer one sorts in between. Run: python3 -m unittest discover tests"""
import importlib.util
import json
import os
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("publish_release_order", HERE / "scripts" / "publish-release.py")
pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr)


def rel(rid, tag, version, published):
    return {"id": rid, "tag_name": tag, "name": f"{version} ({tag})" if version else tag,
            "published_at": published, "assets": [{"name": "manifest.json"}]}


# Published in this order; bridge 1 comes after 1.19 but is older firmware.
RELEASES = [
    rel(1, "build-56e31e31", "v1.18.0.2-hz.933.1", "2026-11-12T10:00:00Z"),
    rel(2, "build-9db3616e", "v1.19.0.1-hz.111.1", "2026-12-06T10:00:00Z"),
    rel(3, "build-bridge01", "v1.18.0.3-hz.225.1", "2026-12-07T10:00:00Z"),
    rel(4, "build-noversion", "", "2026-12-08T10:00:00Z"),
]


class Ordering(unittest.TestCase):
    def setUp(self):
        self.api = mock.patch.object(pr, "api", return_value=RELEASES)
        self.download = mock.patch.object(pr, "download",
                                          side_effect=lambda tag, name: json.dumps({"release_tag": tag}).encode())
        self.env = mock.patch.dict(os.environ, {"GITEA_REPOSITORY": "o/r"})
        for m in (self.api, self.download, self.env):
            m.start()
            self.addCleanup(m.stop)

    def newest(self, below=""):
        return pr.newest_manifest(below=below)["release_tag"]

    def test_version_key_order(self):
        labels = ["v1.18.0.2-hz.933.1", "v1.18.0.3-hz.225.1", "v1.19.0-hz.5.1", "v1.19.0.1-hz.100.1",
                  "v1.19.0.1-hz.111.1", "v1.19.0.1-hz.111.2", "v1.20"]
        self.assertEqual(sorted(labels, key=pr.version_key), labels)
        self.assertIsNone(pr.version_key("build-1234"))

    def test_version_key_any_site_label(self):
        self.assertEqual(pr.version_key("v1.19.0.1-pdx.111.2"), pr.version_key("v1.19.0.1-hz.111.2"))
        self.assertLess(pr.version_key("v1.19.0.1-pdx.111.1"), pr.version_key("v1.19.0.1-pdx.112.0"))
        self.assertEqual(pr.version_key("v1.19.0.1-halo-keymind-cascade-dev-d63a64a0"), pr.version_key("v1.19.0.1"))

    def test_newest_is_highest_version_not_last_published(self):
        self.assertEqual(self.newest(), "build-9db3616e")

    def test_previous_of_a_bridge_is_the_release_below_it(self):
        self.assertEqual(self.newest(below="v1.18.0.3-hz.225.1"), "build-56e31e31")
        self.assertEqual(self.newest(below="v1.19.0.1-hz.100.1"), "build-bridge01")
        self.assertEqual(self.newest(below="v1.20.0.0-hz.1.1"), "build-9db3616e")

    def test_nothing_below_the_oldest(self):
        self.assertIsNone(pr.newest_manifest(below="v1.18.0.2-hz.933.1"))

    def test_unreadable_version_falls_back_to_the_newest(self):
        self.assertEqual(self.newest(below="dev-build"), "build-9db3616e")

    def test_behind_compares_with_the_highest_version(self):
        with mock.patch.object(pr, "download", return_value=json.dumps(
                {"release_tag": "build-9db3616e", "upstream_commit": "d63a"}).encode()), \
                mock.patch.object(pr, "git") as git:
            git.return_value.returncode = 0
            self.assertFalse(pr.upstream_behind("/src", "abcd"))
        git.assert_called_once_with("/src", "merge-base", "--is-ancestor", "d63a", "abcd")


class BridgeNote(unittest.TestCase):
    def notes(self, env):
        posted = []

        def api(method, path, body=None, content_type=None):
            if method == "GET":
                return []
            posted.append(json.loads(body))
            return {"id": 1}

        m = {"release_tag": "build-x", "firmware_version": "v1.18.0.3-hz.225.1", "upstream_commit": "u",
             "source_commit": "s", "code_fingerprint": "f", "patches": {}, "targets": {}}
        with mock.patch.dict(os.environ, {"GITEA_REPOSITORY": "o/r", "MOTATOOL": "true"}), \
                mock.patch.object(pr, "release_exists", return_value=False), \
                mock.patch.object(pr, "newest_manifest", return_value=None) as newest, \
                mock.patch.object(pr, "api", api), \
                mock.patch.object(Path, "write_text"):
            pr.publish(m, [], env, Path("/nonexistent"))
        newest.assert_called_with(below="v1.18.0.3-hz.225.1")
        return posted[0]["body"]

    def test_chosen_commit_is_marked(self):
        self.assertIn("not an upstream release", self.notes({"UPSTREAM_TAG": ""}))

    def test_upstream_release_is_not_marked(self):
        self.assertNotIn("not an upstream release", self.notes({"UPSTREAM_TAG": "v1.19.0.1-halo"}))


if __name__ == "__main__":
    unittest.main()
