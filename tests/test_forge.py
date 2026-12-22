"""publish-release.py against fake Gitea and GitHub release APIs (local HTTP server)."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("publish_release_forge", HERE / "scripts" / "publish-release.py")
pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr)


class Fake(BaseHTTPRequestHandler):
    """Records requests; answers from `routes` ((method, path) -> (status, headers, body))."""
    routes: dict = {}
    seen: list = []

    def handle_one(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self.seen.append((self.command, self.path, dict(self.headers), body))
        status, headers, out = self.routes.get((self.command, self.path), (404, {}, b'{"message":"Not Found"}'))
        if isinstance(out, (dict, list)):
            out = json.dumps(out).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PATCH = do_DELETE = handle_one

    def log_message(self, *args):
        pass


class ForgeTest(unittest.TestCase):
    def setUp(self):
        Fake.routes, Fake.seen = {}, []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        # A second server stands in for the storage host GitHub redirects downloads to.
        self.storage = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.storage.serve_forever, args=(0.02,), daemon=True).start()
        self.storage_base = f"http://127.0.0.1:{self.storage.server_port}"
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GITEA_", "GITHUB_", "RELEASE_FORGE"))}
        self.env = mock.patch.dict(os.environ, clean, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        for s in (self.server, self.storage):
            s.shutdown()
            s.server_close()

    def github(self):
        os.environ.update(GITHUB_REPOSITORY="o/r", GITHUB_TOKEN="ghs_secret", GITHUB_API_URL=self.base)

    def gitea(self):
        os.environ.update(GITEA_REPOSITORY="o/r", GITEA_TOKEN="gt_secret", GITEA_SERVER_URL=self.base)


class ForgeChoice(ForgeTest):
    def test_gitea_when_gitea_variables_are_set_even_with_github_ones(self):
        self.gitea()
        os.environ.update(GITHUB_REPOSITORY="x/y")    # Gitea Actions sets these too
        self.assertEqual(pr.forge(), "gitea")
        self.assertEqual(pr.repo(), "o/r")

    def test_github_otherwise(self):
        self.github()
        self.assertEqual(pr.forge(), "github")

    def test_explicit_choice_and_bad_value(self):
        self.gitea()
        os.environ["RELEASE_FORGE"] = "github"
        self.assertEqual(pr.forge(), "github")
        os.environ["RELEASE_FORGE"] = "gitlab"
        with self.assertRaises(SystemExit):
            pr.forge()


class GitHub(ForgeTest):
    def setUp(self):
        super().setUp()
        self.github()

    def test_list_releases_drops_drafts(self):
        Fake.routes[("GET", "/repos/o/r/releases?per_page=50")] = (200, {}, [
            {"tag_name": "a", "draft": False}, {"tag_name": "b", "draft": True}])
        self.assertEqual([r["tag_name"] for r in pr.list_releases()], ["a"])
        method, path, headers, _ = Fake.seen[0]
        self.assertEqual(headers["Authorization"], "Bearer ghs_secret")

    def test_release_exists(self):
        Fake.routes[("GET", "/repos/o/r/releases/tags/build-1")] = (200, {}, {"id": 1})
        self.assertTrue(pr.release_exists("build-1"))
        self.assertFalse(pr.release_exists("build-2"))

    def test_download_follows_redirect_without_the_token(self):
        Fake.routes[("GET", "/repos/o/r/releases/tags/build-1")] = (200, {}, {"id": 1, "assets": [
            {"name": "manifest.json", "url": f"{self.base}/repos/o/r/releases/assets/9"}]})
        Fake.routes[("GET", "/repos/o/r/releases/assets/9")] = (302, {"Location": f"{self.storage_base}/blob?sig=1"}, b"")
        Fake.routes[("GET", "/blob?sig=1")] = (200, {}, b'{"ok": 1}')
        self.assertEqual(pr.download("build-1", "manifest.json"), b'{"ok": 1}')
        asset_req = next(h for m, p, h, _ in Fake.seen if p == "/repos/o/r/releases/assets/9")
        self.assertEqual(asset_req["Authorization"], "Bearer ghs_secret")
        self.assertEqual(asset_req["Accept"], "application/octet-stream")
        storage_req = next(h for m, p, h, _ in Fake.seen if p == "/blob?sig=1")
        self.assertNotIn("Authorization", storage_req)

    def test_download_missing_asset(self):
        Fake.routes[("GET", "/repos/o/r/releases/tags/build-1")] = (200, {}, {"id": 1, "assets": []})
        with self.assertRaises(FileNotFoundError):
            pr.download("build-1", "manifest.json")

    def test_upload_sends_raw_bytes_to_upload_url(self):
        f = Path(tempfile.mkdtemp()) / "a b.hex"
        f.write_bytes(b"\x00\x01data")
        Fake.routes[("POST", "/uploads/repos/o/r/releases/7/assets?name=a%20b.hex")] = (201, {}, {"id": 3})
        pr.upload({"id": 7, "upload_url": f"{self.base}/uploads/repos/o/r/releases/7/assets{{?name,label}}"}, f)
        method, path, headers, body = Fake.seen[-1]
        self.assertEqual(body, b"\x00\x01data")
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Authorization"], "Bearer ghs_secret")

    def test_publish_creates_release_and_uploads(self):
        out = Path(tempfile.mkdtemp())
        asset = out / "x.uf2"
        asset.write_bytes(b"uf2")
        Fake.routes[("POST", "/repos/o/r/releases")] = (201, {}, {
            "id": 7, "upload_url": f"{self.base}/uploads/repos/o/r/releases/7/assets{{?name,label}}"})
        Fake.routes[("POST", "/uploads/repos/o/r/releases/7/assets?name=x.uf2")] = (201, {}, {"id": 1})
        manifest = {"release_tag": "build-1", "firmware_version": "v1.19.0.1-pdx.1.0", "upstream_commit": "u",
                    "source_commit": "s", "code_fingerprint": "f", "patches": {}, "targets": {}}
        Fake.routes[("GET", "/repos/o/r/releases?per_page=50")] = (200, {}, [])
        Fake.routes[("PATCH", "/repos/o/r/releases/7")] = (200, {}, {"id": 7})
        os.environ.update(MOTATOOL="true", GITHUB_SHA="abc123")
        with mock.patch.object(pr, "newest_manifest", return_value=None):
            pr.publish(manifest, [asset], {"UPSTREAM_TAG": "v1", "UPSTREAM_URL": "", "NONCODE_RE": "x"}, out)
        created = json.loads(next(b for m, p, h, b in Fake.seen if (m, p) == ("POST", "/repos/o/r/releases")))
        self.assertEqual(created["tag_name"], "build-1")
        self.assertEqual(created["target_commitish"], "abc123")
        self.assertTrue(any(p.endswith("?name=x.uf2") for m, p, h, b in Fake.seen))


class Gitea(ForgeTest):
    def setUp(self):
        super().setUp()
        self.gitea()

    def test_list_and_download(self):
        Fake.routes[("GET", "/api/v1/repos/o/r/releases?limit=50")] = (200, {}, [{"tag_name": "a"}])
        Fake.routes[("GET", "/o/r/releases/download/build-1/manifest.json")] = (200, {}, b"{}")
        self.assertEqual(len(pr.list_releases()), 1)
        self.assertEqual(pr.download("build-1", "manifest.json"), b"{}")
        self.assertTrue(all(h["Authorization"] == "token gt_secret" for m, p, h, b in Fake.seen))

    def test_upload_is_multipart_by_release_id(self):
        f = Path(tempfile.mkdtemp()) / "x.hex"
        f.write_bytes(b"hexdata")
        Fake.routes[("POST", "/api/v1/repos/o/r/releases/7/assets?name=x.hex")] = (201, {}, {"id": 1})
        pr.upload({"id": 7}, f)
        method, path, headers, body = Fake.seen[-1]
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b"hexdata", body)
        self.assertIn(b'filename="x.hex"', body)


class FakeStore:
    """A forge's releases behind pr.api: what is there after each call. fail(method, path)
    makes that call fail, before or after it took effect."""

    def __init__(self):
        self.releases, self.next_id, self.fail = [], 1, lambda method, path: None

    def __call__(self, method, path, body=None, content_type=None):
        when = self.fail(method, path)
        if when == "before":
            raise urllib.error.URLError("down")
        result = self.act(method, path, body)
        if when == "after":
            raise TimeoutError("no answer")
        return result

    def act(self, method, path, body):
        tail = path.split("/releases", 1)[1]
        if method == "GET" and tail.startswith("?"):
            return [dict(r) for r in self.releases]
        if method == "GET":         # as Gitea does, drafts too
            found = [r for r in self.releases if tail == "/tags/" + r["tag_name"]]
            if not found:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return dict(found[0])
        if method == "POST" and not tail:
            new = json.loads(body)
            if any(r["tag_name"] == new["tag_name"] for r in self.releases):
                raise urllib.error.HTTPError(path, 409, "Conflict", {}, None)
            self.releases.append({**new, "id": self.next_id, "assets": []})
            self.next_id += 1
            return dict(self.releases[-1])
        release = next(r for r in self.releases if r["id"] == int(tail.split("/")[1]))
        if method == "POST":
            release["assets"].append(tail.split("name=")[1])
        elif method == "PATCH":
            release.update(json.loads(body))
        elif method == "DELETE":
            self.releases.remove(release)


class PublishIsAllOrNothing(ForgeTest):
    ASSETS = ["manifest.json", "a.hex", "b.uf2"]

    def setUp(self):
        super().setUp()
        self.gitea()
        os.environ["MOTATOOL"] = "true"
        self.store = FakeStore()
        self.out = Path(tempfile.mkdtemp())
        for name in self.ASSETS:
            (self.out / name).write_text("{}")
        p = mock.patch.object(pr, "api", self.store)
        p.start()
        self.addCleanup(p.stop)

    def publish(self):
        manifest = {"release_tag": "build-1", "firmware_version": "v1-hz.1.1", "upstream_commit": "u",
                    "source_commit": "s", "code_fingerprint": "f", "patches": {}, "targets": {}}
        with mock.patch.object(pr, "newest_manifest", return_value=None):
            pr.publish(manifest, [self.out / n for n in self.ASSETS], {}, self.out)

    def published(self):
        return [(r["tag_name"], r["assets"]) for r in self.store.releases if not r["draft"]]

    def test_failure_at_every_call_never_shows_a_partial_release_and_a_rerun_completes_it(self):
        complete = [("build-1", self.ASSETS)]
        steps = [("DELETE", "/releases/"), ("POST", "/releases"), *(("POST", "name=" + n) for n in self.ASSETS),
                 ("PATCH", "/releases/")]
        for step in steps:
            for when in ("before", "after"):
                with self.subTest(step=step, when=when):
                    self.store.releases = [{"tag_name": "build-1", "draft": True, "id": 99, "assets": ["a.hex"]},
                                           {"tag_name": "build-2", "draft": True, "id": 98, "assets": []}]
                    self.store.fail = lambda m, p: when if (
                        m == step[0] and (p.endswith(step[1]) if m == "POST" else step[1] in p)) else None
                    with self.assertRaises(OSError):
                        self.publish()
                    # Only a publish whose answer got lost may show, and that one is complete.
                    self.assertEqual(self.published(), complete if (step[0], when) == ("PATCH", "after") else [])
                    self.assertEqual(pr.release_exists("build-1"), bool(self.published()))
                    self.store.fail = lambda m, p: None
                    self.publish()
                    self.assertEqual(self.published(), complete)
                    self.assertIn("build-2", [r["tag_name"] for r in self.store.releases])   # not ours to delete

    def test_published_release_is_never_touched(self):
        self.store.releases = [{"tag_name": "build-1", "draft": False, "id": 5, "assets": ["old"]}]
        self.publish()
        self.assertEqual(self.published(), [("build-1", ["old"])])


if __name__ == "__main__":
    unittest.main()
