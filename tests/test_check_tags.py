import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch


# Ensure .github/scripts is importable
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import check_tags  # noqa: E402


CONFIG_DOC = {
    "architecture": "amd64",
    "os": "linux",
    "config": {"Env": ["TOKEN_MONITOR_CLIENTS=hermes"], "Labels": {"Id": "ignored"}},
    "rootfs": {"type": "layers", "diff_ids": []},
}


def _config_bytes(payload=None) -> bytes:
    return json.dumps(CONFIG_DOC if payload is None else payload, sort_keys=True).encode("utf-8")


def _write_tar(path: Path, entries) -> Path:
    """Build a docker-save-shaped tar. entries are (name, bytes|None|('symlink', target))."""
    with tarfile.open(path, "w") as tar:
        for name, payload in entries:
            info = tarfile.TarInfo(name)
            if payload is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif isinstance(payload, tuple) and payload[0] == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = payload[1]
                tar.addfile(info)
            else:
                info.size = len(payload)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(payload))
    return path


def _manifest(rows) -> bytes:
    return json.dumps(rows).encode("utf-8")


class CheckTagsTests(unittest.TestCase):
    def setUp(self):
        output = io.StringIO()
        self.enterContext(redirect_stdout(output))
        self.enterContext(redirect_stderr(output))

    def test_extract_digest_from_config(self):
        sample = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "config": {
                "mediaType": "application/vnd.docker.container.image.v1+json",
                "size": 1234,
                "digest": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
            },
            "layers": [],
        }
        digest = check_tags.extract_digest(sample)
        self.assertEqual(
            digest,
            "sha256:1111111111111111111111111111111111111111111111111111111111111111",
        )

    def test_rejects_descriptor_and_manifest_list(self):
        sample_desc = {
            "Descriptor": {
                "digest": "sha256:2222222222222222222222222222222222222222222222222222222222222222"
            }
        }
        with self.assertRaises(ValueError):
            check_tags.extract_digest(sample_desc)

        sample_list = {
            "manifests": [
                {
                    "platform": {"os": "linux", "architecture": "amd64"},
                    "digest": "sha256:3333333333333333333333333333333333333333333333333333333333333333",
                }
            ]
        }
        with self.assertRaises(ValueError):
            check_tags.extract_digest(sample_list)

    def test_extract_digest_raises_on_invalid_data(self):
        for data in ({}, [], {"schemaVersion": 2, "config": {"digest": "sha256:abc"}},
                     {"schemaVersion": 1, "config": {"digest": "sha256:" + "a" * 64}}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                check_tags.extract_digest(data)

    @patch("subprocess.run")
    def test_inspect_manifest_invokes_docker_cli(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='{"config": {"digest": "sha256:abc"}}')
        res = check_tags.inspect_manifest("ghcr.io/test/image:v1")
        self.assertEqual(res, {"config": {"digest": "sha256:abc"}})
        mock_run.assert_called_once_with(
            ["docker", "manifest", "inspect", "ghcr.io/test/image:v1"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    @patch("subprocess.run")
    def test_inspect_manifest_raises_on_nonzero_exit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr="no such manifest")
        with self.assertRaises(RuntimeError) as ctx:
            check_tags.inspect_manifest("ghcr.io/test/image:v1")
        self.assertIn("failed for ghcr.io/test/image:v1", str(ctx.exception))
    @patch("check_tags.inspect_manifest")
    def test_check_tags_match_success(self, mock_inspect):
        digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        mock_inspect.return_value = {
            "schemaVersion": 2, "config": {"digest": digest}
        }
        matched, result = check_tags.check_tags_match(
            repo="ghcr.io/agathonli/token-monitor-agent",
            tags=["v0.77.0", "latest", "overlay-abc1234"],
        )
        self.assertTrue(matched)
        self.assertEqual(result, digest)
        self.assertEqual(mock_inspect.call_count, 3)

    @patch("check_tags.inspect_manifest")
    def test_check_tags_match_mismatched_digest(self, mock_inspect):
        mock_inspect.side_effect = [
            {"schemaVersion": 2, "config": {"digest": "sha256:" + "1" * 64}},
            {"schemaVersion": 2, "config": {"digest": "sha256:" + "1" * 64}},
            {"schemaVersion": 2, "config": {"digest": "sha256:" + "2" * 64}},
        ]
        matched, result = check_tags.check_tags_match(
            repo="ghcr.io/agathonli/token-monitor-agent",
            tags=["v0.77.0", "latest", "overlay-abc1234"],
        )
        self.assertFalse(matched)
        self.assertIn("digest mismatch", result)

    @patch("check_tags.inspect_manifest")
    def test_check_tags_match_missing_or_failed(self, mock_inspect):
        mock_inspect.side_effect = RuntimeError("manifest not found")
        matched, result = check_tags.check_tags_match(
            repo="ghcr.io/agathonli/token-monitor-agent",
            tags=["v0.77.0", "latest", "overlay-abc1234"],
        )
        self.assertFalse(matched)
        self.assertIn("inspection failed", result)

    @patch("check_tags.inspect_manifest")
    def test_schedule_retries_failed_publication_and_skips_after_recovery(self, mock_inspect):
        manifest = {"schemaVersion": 2, "config": {"digest": "sha256:" + "a" * 64}}
        tags = ["v1", "latest", "overlay-sha"]
        mock_inspect.side_effect = [manifest, manifest, RuntimeError("overlay not published")]
        self.assertTrue(check_tags.should_build("schedule", False, "ghcr.io/test/image", tags)[0])
        mock_inspect.side_effect = None
        mock_inspect.return_value = manifest
        self.assertFalse(check_tags.should_build("schedule", False, "ghcr.io/test/image", tags)[0])

    @patch("check_tags.inspect_manifest")
    def test_lookup_timeout_requires_rebuild(self, mock_inspect):
        mock_inspect.side_effect = subprocess.TimeoutExpired("docker", 30)
        self.assertTrue(check_tags.should_build("schedule", False, "ghcr.io/test/image", ["v1"])[0])

    def test_should_build_forced_events(self):
        for event in ("push", "workflow_dispatch"):
            build, reason = check_tags.should_build(
                event_name=event,
                sync_changed=False,
                repo="ghcr.io/test/image",
                tags=["v1", "latest", "overlay-sha"],
            )
            self.assertTrue(build, f"Expected event {event} to force build")
            self.assertIn("forced", reason)

    def test_should_build_on_sync_changed(self):
        build, reason = check_tags.should_build(
            event_name="schedule",
            sync_changed=True,
            repo="ghcr.io/test/image",
            tags=["v1", "latest", "overlay-sha"],
        )
        self.assertTrue(build)
        self.assertIn("updated", reason)

    @patch("check_tags.check_tags_match")
    def test_should_build_schedule_skips_when_tags_match(self, mock_match):
        mock_match.return_value = (True, "sha256:matched")
        build, reason = check_tags.should_build(
            event_name="schedule",
            sync_changed=False,
            repo="ghcr.io/test/image",
            tags=["v1", "latest", "overlay-sha"],
        )
        self.assertFalse(build)
        self.assertIn("all tags exist and match", reason)

    @patch("check_tags.check_tags_match")
    def test_should_build_schedule_rebuilds_when_tags_mismatch_or_missing(self, mock_match):
        mock_match.return_value = (False, "tag overlay-sha missing")
        build, reason = check_tags.should_build(
            event_name="schedule",
            sync_changed=False,
            repo="ghcr.io/test/image",
            tags=["v1", "latest", "overlay-sha"],
        )
        self.assertTrue(build)
        self.assertIn("rebuild needed", reason)


    @patch("check_tags.check_tags_match")
    def test_verify_published_tags_success(self, mock_match):
        digest = "sha256:" + "a" * 64
        mock_match.return_value = (True, digest)
        check_tags.verify_published_tags("ghcr.io/test/image", ["v1", "latest"], digest)

    @patch("check_tags.check_tags_match")
    def test_verify_rejects_matching_but_old_tags(self, mock_match):
        mock_match.return_value = (True, "sha256:" + "a" * 64)
        with self.assertRaisesRegex(RuntimeError, "tested image"):
            check_tags.verify_published_tags("ghcr.io/test/image", ["v1", "latest"], "sha256:" + "b" * 64)

    @patch("check_tags.check_tags_match")
    def test_verify_published_tags_failure_raises(self, mock_match):
        mock_match.return_value = (False, "overlay tag missing")
        with self.assertRaises(RuntimeError) as ctx:
            check_tags.verify_published_tags("ghcr.io/test/image", ["v1", "latest"], "sha256:" + "a" * 64)
        self.assertIn("overlay tag missing", str(ctx.exception))

    def test_write_output_to_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out_file = Path(directory) / "output"
            with patch.dict("os.environ", {"GITHUB_OUTPUT": str(out_file)}):
                check_tags.write_output(build="true", can_push="false")
            self.assertEqual(out_file.read_text(), "build=true\ncan_push=false\n")

    @patch("check_tags.check_tags_match")
    def test_main_decide(self, mock_match):
        mock_match.return_value = (True, "sha256:abc")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        out_file = Path(directory.name) / "output"
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(out_file)}):
            ret = check_tags.main([
                "decide",
                "--repo", "ghcr.io/test/image",
                "--tags", "v1", "latest",
                "--event", "schedule",
                "--changed", "false",
            ])
            self.assertEqual(ret, 0)
            content = out_file.read_text()
            self.assertIn("build=false\n", content)


    @patch("check_tags.verify_published_tags")
    def test_main_verify_success(self, mock_verify):
        mock_verify.return_value = None
        digest = "sha256:" + "a" * 64
        ret = check_tags.main(["verify", "--repo", "ghcr.io/test/image", "--tags", "v1", "latest", "--expected-digest", digest])
        self.assertEqual(ret, 0)
        mock_verify.assert_called_once_with("ghcr.io/test/image", ["v1", "latest"], digest)

    @patch("check_tags.verify_published_tags")
    def test_main_verify_failure(self, mock_verify):
        mock_verify.side_effect = RuntimeError("failed verification")
        ret = check_tags.main(["verify", "--repo", "ghcr.io/test/image", "--tags", "v1", "latest", "--expected-digest", "sha256:" + "a" * 64])
        self.assertEqual(ret, 1)

    def _run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check_tags.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def _temp_archive(self, entries, name="image.tar"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return _write_tar(Path(directory.name) / name, entries)

    @staticmethod
    def _sha256(payload: bytes) -> str:
        return "sha256:" + hashlib.sha256(payload).hexdigest()

    def test_local_config_digest_containerd_blob_layout(self):
        payload = _config_bytes()
        config_path = "blobs/sha256/" + hashlib.sha256(payload).hexdigest()
        archive = self._temp_archive(
            [
                ("blobs/", None),
                ("blobs/sha256/", None),
                (config_path, payload),
                ("index.json", b'{"schemaVersion":2}'),
                (
                    "manifest.json",
                    _manifest(
                        [
                            {
                                "Config": config_path,
                                "RepoTags": ["token-monitor-agent:smoke"],
                                "Layers": ["blobs/sha256/" + "0" * 64],
                            }
                        ]
                    ),
                ),
            ]
        )
        result = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_tags.py"), "local-config-digest", "--archive", str(archive)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self._sha256(payload) + "\n")
        self.assertEqual(result.stderr, "")

    def test_local_config_digest_legacy_layout_hashes_config_bytes(self):
        misleading = "b" * 64
        payload = (
            b'{"architecture":"amd64","os":"linux","config":{"Labels":{"Id":"sha256:'
            + b"9" * 64
            + b'"}},"rootfs":{"type":"layers","diff_ids":[]}}'
        )
        archive = self._temp_archive(
            [
                (misleading + ".json", payload),
                (misleading + "/VERSION", b"1.0"),
                (
                    "manifest.json",
                    _manifest(
                        [
                            {
                                "Config": misleading + ".json",
                                "RepoTags": ["token-monitor-agent:smoke"],
                                "Layers": [misleading + "/layer.tar"],
                            }
                        ]
                    ),
                ),
            ]
        )
        code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, self._sha256(payload) + "\n")

    def test_local_config_digest_fails_closed_without_stdout(self):
        payload = _config_bytes()
        blob = "blobs/sha256/" + hashlib.sha256(payload).hexdigest()
        cases = {
            "missing manifest": [(blob, payload)],
            "config member missing": [
                ("manifest.json", _manifest([{"Config": blob, "RepoTags": [], "Layers": []}]))
            ],
            "manifest not a list": [("manifest.json", b'{"Config": "x"}'), (blob, payload)],
            "manifest empty list": [("manifest.json", b"[]"), (blob, payload)],
            "multiple rows": [
                ("manifest.json", _manifest([{"Config": blob}, {"Config": blob}])),
                (blob, payload),
            ],
            "config not an object": [
                ("manifest.json", _manifest([{"Config": blob}])),
                (blob, b"[1, 2]"),
            ],
            "manifest not json": [("manifest.json", b"not json"), (blob, payload)],
            "config not json": [("manifest.json", _manifest([{"Config": blob}])), (blob, b"")],
            "config missing": [("manifest.json", _manifest([{"Config": "", "Layers": []}]))],
        }
        for label, entries in cases.items():
            with self.subTest(label):
                archive = self._temp_archive(entries)
                code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
                self.assertNotEqual(code, 0, label)
                self.assertEqual(out, "", label)
                self.assertTrue(err.strip(), label)

    def test_local_config_digest_rejects_ambiguous_members(self):
        payload = _config_bytes()
        blob = "blobs/sha256/" + hashlib.sha256(payload).hexdigest()
        manifest = _manifest([{"Config": blob, "RepoTags": [], "Layers": []}])
        cases = {
            "duplicate manifest.json": [("manifest.json", manifest), ("manifest.json", manifest), (blob, payload)],
            "duplicate config member": [("manifest.json", manifest), (blob, payload), (blob, payload)],
        }
        for label, entries in cases.items():
            with self.subTest(label):
                archive = self._temp_archive(entries)
                code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
                self.assertNotEqual(code, 0, label)
                self.assertEqual(out, "", label)
                self.assertTrue(err.strip(), label)

    def test_local_config_digest_rejects_unsafe_or_non_regular_members(self):
        payload = _config_bytes()
        blob = "blobs/sha256/" + hashlib.sha256(payload).hexdigest()
        for bad_path in ("/etc/passwd", "../escape.json", "blobs/../../escape.json", "windows\\path.json", "C:/win.json"):
            with self.subTest(bad_path):
                archive = self._temp_archive(
                    [
                        (bad_path, payload),
                        ("manifest.json", _manifest([{"Config": bad_path, "RepoTags": [], "Layers": []}])),
                    ]
                )
                code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
                self.assertNotEqual(code, 0, bad_path)
                self.assertEqual(out, "", bad_path)
                self.assertTrue(err.strip(), bad_path)

        non_regular = {
            "symlink config": (blob, ("symlink", "/etc/passwd")),
            "symlink manifest": ("manifest.json", ("symlink", "/etc/passwd")),
            "directory config": (blob, None),
            "directory manifest": ("manifest.json", None),
        }
        for label, (name, member) in non_regular.items():
            with self.subTest(label):
                entries = [
                    ("manifest.json", _manifest([{"Config": blob, "RepoTags": [], "Layers": []}])),
                    (blob, payload),
                ]
                entries = [(name, member) if entry[0] == name else entry for entry in entries]
                archive = self._temp_archive(entries)
                code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
                self.assertNotEqual(code, 0, label)
                self.assertEqual(out, "", label)
                self.assertTrue(err.strip(), label)

    def test_local_config_digest_rejects_oversized_members(self):
        payload = _config_bytes()
        blob = "blobs/sha256/" + hashlib.sha256(payload).hexdigest()
        manifest = _manifest([{"Config": blob, "RepoTags": [], "Layers": []}])

        archive = self._temp_archive([(blob, payload + b" " * 256), ("manifest.json", manifest)])
        with patch.object(check_tags, "MAX_CONFIG_BYTES", 128):
            code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

        archive = self._temp_archive([(blob, payload), ("manifest.json", manifest + b" " * 512)])
        with patch.object(check_tags, "MAX_MANIFEST_BYTES", 128):
            code, out, err = self._run_cli("local-config-digest", "--archive", str(archive))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_local_config_digest_rejects_missing_or_invalid_archive(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        not_tar = Path(directory.name) / "not-a-tar.tar"
        not_tar.write_bytes(b"this is not a tar archive")
        cases = {
            "nonexistent": Path(directory.name) / "absent.tar",
            "directory": Path(directory.name),
            "not a tar": not_tar,
        }
        for label, path in cases.items():
            with self.subTest(label):
                code, out, err = self._run_cli("local-config-digest", "--archive", str(path))
                self.assertNotEqual(code, 0, label)
                self.assertEqual(out, "", label)
                self.assertTrue(err.strip(), label)

    @patch("check_tags.inspect_manifest")
    def test_verify_rejects_all_three_tags_pointing_at_old_image(self, mock_inspect):
        old = "sha256:" + "a" * 64
        mock_inspect.return_value = {"schemaVersion": 2, "config": {"digest": old}}
        with self.assertRaisesRegex(RuntimeError, "tested image"):
            check_tags.verify_published_tags(
                "ghcr.io/agathonli/token-monitor-agent",
                ["v0.77.0", "latest", "overlay-abc1234"],
                "sha256:" + "b" * 64,
            )


if __name__ == "__main__":
    unittest.main()
