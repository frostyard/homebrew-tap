#!/usr/bin/env python3
"""Unit tests for bump_casks.py: no network, no git, no brew.

Every test injects a fake ``gh`` layer (release lookups, downloads, attestation
checks) and a fake git, so the pipeline runs against fixture strings only.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bump_casks as bc


def make_tarball(members: dict[str, bytes]) -> bytes:
    """Return the bytes of a .tar.gz archive holding ``members``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def digest(payload: bytes) -> str:
    """Return ``sha256:<hex>`` for payload bytes, like the GitHub API."""
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def asset(name: str, payload: bytes) -> dict:
    """Return one asset record of a release payload."""
    return {"name": name, "digest": digest(payload)}


class FakeGh:
    """A stand-in for GhClient that serves fixture releases and blobs."""

    def __init__(
        self,
        releases: dict,
        blobs: dict[str, bytes],
        fail_attestation: set[str] | None = None,
        fail_dispatch: set[str] | None = None,
    ) -> None:
        self.releases = releases
        self.blobs = blobs
        self.fail_attestation = fail_attestation or set()
        self.fail_dispatch = fail_dispatch or set()
        self.calls: list[tuple[str, ...]] = []
        self.created_prs: list[dict] = []
        self.pulls: dict[str, tuple[str, int]] = {}
        self.attested: list[tuple[str, str]] = []
        self.dispatched: list[tuple[str, str, str, dict[str, str]]] = []

    def release(self, slug: str, tag: str | None = None) -> dict | None:
        """Return the fixture payload for a slug and tag."""
        self.calls.append(("release", slug, tag or "latest"))
        return self.releases.get((slug, tag))

    def download(self, slug: str, tag: str, name: str, dest: Path) -> Path:
        """Write the fixture blob into ``dest`` and return its path."""
        self.calls.append(("download", slug, tag, name))
        path = dest / name
        path.write_bytes(self.blobs[name])
        return path

    def verify_attestation(self, path: Path, slug: str, tag: str) -> None:
        """Accept the attestation unless the fixture names this asset."""
        self.calls.append(("attest", slug, path.name, tag))
        if path.name in self.fail_attestation:
            raise bc.BumpError(f"build attestation of {path.name} does not verify: no attestation found")
        self.attested.append((path.name, tag))

    def create_pr(self, slug: str, base: str, head: str, title: str, body: str) -> str:
        """Record the PR that the script would open."""
        self.calls.append(("create_pr", slug, base, head, title))
        self.created_prs.append({"slug": slug, "base": base, "head": head, "title": title, "body": body})
        return f"https://github.com/{slug}/pull/{len(self.created_prs)}"

    def find_pr(self, slug: str, head: str) -> tuple[str, int] | None:
        """Return the fixture PR for a head branch, if any."""
        self.calls.append(("find_pr", slug, head))
        return self.pulls.get(head)

    def dispatch_workflow(self, slug, workflow, ref, inputs=None):
        """Record a dispatched check workflow; fail the names in the fixture."""
        self.calls.append(("dispatch", slug, workflow, ref))
        self.dispatched.append((slug, workflow, ref, dict(inputs or {})))
        if workflow in self.fail_dispatch:
            raise RuntimeError("HTTP 403: Resource not accessible by integration")


class FakeGit:
    """A stand-in for git that records calls and knows its branches."""

    def __init__(self) -> None:
        self.branches: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple[str, ...]] = []
        self.staged = ""
        self.fetched = ""

    def __call__(self, argv: list[str], cwd: Path) -> str:
        """Record Git calls and model the parent and tree of a pushed bump."""
        self.calls.append(tuple(argv))
        if argv[:2] == ["rev-parse", "--abbrev-ref"]:
            return "main\n"
        if argv[:2] == ["rev-parse", "--verify"]:
            return f"{self.fetched}\n" if argv[-1] == "FETCH_HEAD" else "base-oid\n"
        if argv[0] == "ls-remote":
            ref = argv[-1]
            return f"{ref}-oid\t{ref}\n" if ref in self.branches else ""
        if argv[0] == "fetch":
            assert argv[-1] in self.branches
            self.fetched = argv[-1] + "-oid"
        if argv[0] == "add":
            self.staged = digest((cwd / argv[-1]).read_bytes())
        if argv[0] == "write-tree":
            return f"{self.staged}\n"
        if argv[0] == "push":
            self.branches[f"refs/heads/{argv[-1]}"] = ("base-oid", self.staged)
        if argv[0] == "show":
            parent, tree = self.branches[argv[-1].removesuffix("-oid")]
            return f"{parent}\n{tree}\n"
        return ""


CHAIRLIFT_TEMPLATE = """cask "chairlift" do
  arch arm: "arm64", intel: "amd64"
  os linux: "linux"

  version "{version}"
  sha256 arm64_linux:  "{arm64}",
         x86_64_linux: "{amd64}"

  url "https://github.com/frostyard/chairlift/releases/download/v#{{version}}/chairlift_#{{version}}_linux_#{{arch}}.tar.gz"
  name "ChairLift"
  homepage "https://github.com/frostyard/chairlift"

  binary "chairlift"
  binary "data/chairlift-wrapper.sh", target: "chairlift-wrapper"
  artifact "data/org.frostyard.ChairLift.desktop",
           target: "#{{Dir.home}}/.local/share/applications/org.frostyard.ChairLift.desktop"
end
"""

GENERIC_TEMPLATE = """cask "{name}" do
  arch arm: "arm64", intel: "amd64"

  version "{version}"
  sha256 arm64_linux:  "{arm64}",
         x86_64_linux: "{amd64}"

  url "https://github.com/frostyard/{name}/releases/download/v#{{version}}/{name}_#{{version}}_linux_#{{arch}}.tar.gz"

  binary "{name}"
end
"""

NSL_TEMPLATE = """cask "nsl" do
  version "{version}"

  on_linux do
    on_arm do
      sha256 "{arm64}"
      url "https://github.com/frostyard/nsl/releases/download/v#{{version}}/nsl_linux_arm64.tar.gz"
    end
    on_intel do
      sha256 "{amd64}"
      url "https://github.com/frostyard/nsl/releases/download/v#{{version}}/nsl_linux_amd64.tar.gz"
    end
  end

  name "nsl"
  homepage "https://github.com/frostyard/nsl"

  binary "nsl"
end
"""


class BumpTestCase(unittest.TestCase):
    """Shared fixture builders."""

    def setUp(self) -> None:
        """Create a temporary tap directory."""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tap = Path(self._tmp.name)
        (self.tap / "Casks").mkdir()

    def write(self, name: str, text: str, directory: str = "Casks") -> Path:
        """Write one cask or formula file and return its path."""
        (self.tap / directory).mkdir(exist_ok=True)
        path = self.tap / directory / f"{name}.rb"
        path.write_text(text, encoding="utf-8")
        return path

    def run_item(self, bumper: bc.Bumper, path: Path, kind: str) -> bc.ItemResult:
        """Run one item with the script's diff output captured."""
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            result = bc.bump_item(bumper, path, kind)
        self.output = captured.getvalue()
        return result

    def bumper(self, gh: FakeGh, dry_run: bool = True, git: FakeGit | None = None, base_ref: str = "main") -> bc.Bumper:
        """Return a Bumper wired to the fakes; brew style is a no-op."""
        return bc.Bumper(
            tap_dir=self.tap,
            base_ref=base_ref,
            dry_run=dry_run,
            gh=gh,
            style=lambda path: None,
            git=git or FakeGit(),
        )

    def generic_fixture(self, name: str, old_version: str, new_version: str):
        """Build a cask, its old release and its new release for any name."""
        old_amd64 = make_tarball({name: b"old-amd64"})
        old_arm64 = make_tarball({name: b"old-arm64"})
        new_amd64 = make_tarball({name: b"new-amd64"})
        new_arm64 = make_tarball({name: b"new-arm64"})
        text = GENERIC_TEMPLATE.format(
            name=name,
            version=old_version,
            amd64=digest(old_amd64).split(":")[1],
            arm64=digest(old_arm64).split(":")[1],
        )
        slug = f"frostyard/{name}"
        releases = {
            (slug, None): {
                "tag_name": f"v{new_version}",
                "assets": [
                    asset(f"{name}_{new_version}_linux_amd64.tar.gz", new_amd64),
                    asset(f"{name}_{new_version}_linux_arm64.tar.gz", new_arm64),
                ],
            },
            (slug, f"v{old_version}"): {
                "tag_name": f"v{old_version}",
                "assets": [
                    asset(f"{name}_{old_version}_linux_amd64.tar.gz", old_amd64),
                    asset(f"{name}_{old_version}_linux_arm64.tar.gz", old_arm64),
                ],
            },
        }
        blobs = {
            f"{name}_{new_version}_linux_amd64.tar.gz": new_amd64,
            f"{name}_{new_version}_linux_arm64.tar.gz": new_arm64,
        }
        return text, releases, blobs

    def chairlift_fixture(
        self, old_version: str, new_version: str, *, arm64_wrapper_path: str = "./data/chairlift-wrapper.sh"
    ):
        """Build a chairlift-style cask plus matching old and new releases."""

        def archive(binary: bytes, wrapper_path: str = "data/chairlift-wrapper.sh") -> bytes:
            return make_tarball({
                "chairlift": binary,
                wrapper_path: b"wrapper",
                "data/org.frostyard.ChairLift.desktop": b"desktop",
            })

        old_amd64 = archive(b"old-amd64")
        old_arm64 = archive(b"old-arm64")
        new_amd64 = archive(b"new-amd64")
        new_arm64 = archive(b"new-arm64", arm64_wrapper_path)
        checksums = (
            f"{digest(new_amd64).split(':')[1]}  chairlift_{new_version}_linux_amd64.tar.gz\n"
            f"{digest(new_arm64).split(':')[1]}  chairlift_{new_version}_linux_arm64.tar.gz\n"
        ).encode()
        text = CHAIRLIFT_TEMPLATE.format(
            version=old_version,
            amd64=digest(old_amd64).split(":")[1],
            arm64=digest(old_arm64).split(":")[1],
        )
        old_payload = {
            "tag_name": f"v{old_version}",
            "assets": [
                asset(f"chairlift_{old_version}_linux_amd64.tar.gz", old_amd64),
                asset(f"chairlift_{old_version}_linux_arm64.tar.gz", old_arm64),
            ],
        }
        new_payload = {
            "tag_name": f"v{new_version}",
            "assets": [
                asset(f"chairlift_{new_version}_linux_amd64.tar.gz", new_amd64),
                asset(f"chairlift_{new_version}_linux_arm64.tar.gz", new_arm64),
                asset("checksums.txt", checksums),
            ],
        }
        blobs = {
            f"chairlift_{new_version}_linux_amd64.tar.gz": new_amd64,
            f"chairlift_{new_version}_linux_arm64.tar.gz": new_arm64,
            "checksums.txt": checksums,
        }
        releases = {("frostyard/chairlift", None): new_payload, ("frostyard/chairlift", f"v{old_version}"): old_payload}
        return text, releases, blobs, new_payload


class CurrentTests(BumpTestCase):
    """Items that need no change."""

    def test_current_cask_reports_current_and_makes_no_write(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.11.2", "0.11.2")
        path = self.write("chairlift", text)
        result = self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertEqual(result.status, "current")
        self.assertEqual(result.current, "0.11.2")
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_latest_older_than_current_reports_current(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.9.0", "0.10.0")
        path = self.write("chairlift", text)
        releases[("frostyard/chairlift", None)] = {"tag_name": "v0.8.0", "assets": []}
        result = self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertEqual(result.status, "current")
        self.assertEqual(result.latest, "0.8.0")

    def test_version_compare_orders_dotted_versions(self) -> None:
        self.assertTrue(bc.version_less("0.9.0", "0.10.0"))
        self.assertTrue(bc.version_less("0.11.2", "0.12.0"))
        self.assertFalse(bc.version_less("0.10.0", "0.10.0"))
        self.assertFalse(bc.version_less("1.0.0", "0.99.9"))


class ReleaseHookTests(BumpTestCase):
    """Files that a release updates themselves."""

    def test_goreleaser_header_is_skipped_without_api_calls(self) -> None:
        text = (
            "# This file was generated by GoReleaser. DO NOT EDIT.\n"
            + NSL_TEMPLATE.format(version="0.11.0", arm64="a" * 64, amd64="b" * 64)
        )
        path = self.write("nsl", text)
        gh = FakeGh({}, {})
        result = self.run_item(self.bumper(gh), path, "cask")
        self.assertEqual(result.status, "release-hook")
        self.assertEqual(gh.calls, [])
        self.assertEqual(path.read_text(encoding="utf-8"), text)


class UnsupportedTests(BumpTestCase):
    """Files the script does not handle."""

    def test_file_without_release_url_is_unsupported(self) -> None:
        path = self.write("local", 'cask "local" do\n  version "1.0.0"\n  url "https://example.com/x.tar.gz"\nend\n')
        gh = FakeGh({}, {})
        result = self.run_item(self.bumper(gh), path, "cask")
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(gh.calls, [])


class StaleCaskTests(BumpTestCase):
    """Stale casks that must be bumped."""

    def test_chairlift_style_dry_run_rewrites_hashes_and_version(self) -> None:
        text, releases, blobs, new_payload = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        result = self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertEqual(result.status, "verified")
        self.assertEqual((result.current, result.latest), ("0.10.1", "0.11.2"))
        # The dry run restores the file through git; the fake records the call.
        edited = bc.edit_text(
            text,
            {
                bc.cask_hashes(text)[0]: bc.strip_digest(new_payload["assets"][1]["digest"]),
                bc.cask_hashes(text)[1]: bc.strip_digest(new_payload["assets"][0]["digest"]),
            },
            "0.10.1",
            "0.11.2",
        )
        self.assertIn('version "0.11.2"', edited)
        self.assertIn("v#{version}", edited)
        self.assertNotIn("0.10.1", edited)

    def test_nsl_layout_without_header_maps_assets_without_version(self) -> None:
        old_amd64 = make_tarball({"nsl": b"old-amd64"})
        old_arm64 = make_tarball({"nsl": b"old-arm64"})
        new_amd64 = make_tarball({"nsl": b"new-amd64"})
        new_arm64 = make_tarball({"nsl": b"new-arm64"})
        text = NSL_TEMPLATE.format(
            version="0.11.0",
            arm64=digest(old_arm64).split(":")[1],
            amd64=digest(old_amd64).split(":")[1],
        )
        path = self.write("nsl", text)
        old_payload = {
            "tag_name": "v0.11.0",
            "assets": [asset("nsl_linux_amd64.tar.gz", old_amd64), asset("nsl_linux_arm64.tar.gz", old_arm64)],
        }
        new_payload = {
            "tag_name": "v0.12.0",
            "assets": [asset("nsl_linux_amd64.tar.gz", new_amd64), asset("nsl_linux_arm64.tar.gz", new_arm64)],
        }
        blobs = {"nsl_linux_amd64.tar.gz": new_amd64, "nsl_linux_arm64.tar.gz": new_arm64}
        releases = {("frostyard/nsl", None): new_payload, ("frostyard/nsl", "v0.11.0"): old_payload}
        gh = FakeGh(releases, blobs)
        result = self.run_item(self.bumper(gh), path, "cask")
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.latest, "0.12.0")
        # The asset names carry no version, so both new names equal the old ones.
        self.assertEqual(bc.new_asset_name("nsl_linux_arm64.tar.gz", "0.11.0", "0.12.0"), "nsl_linux_arm64.tar.gz")
        self.assertIn(("download", "frostyard/nsl", "v0.12.0", "nsl_linux_arm64.tar.gz"), gh.calls)

    def test_formula_version_comes_from_the_url(self) -> None:
        old = make_tarball({"tool": b"old"})
        new = make_tarball({"tool": b"new"})
        text = (
            'class Tool < Formula\n  desc "x"\n'
            '  url "https://github.com/frostyard/tool/releases/download/v0.9.0/tool_0.9.0_linux_amd64.tar.gz"\n'
            f'  sha256 "{digest(old).split(":")[1]}"\n'
            '  def install\n    bin.install "tool"\n  end\nend\n'
        )
        path = self.write("tool", text, directory="Formula")
        releases = {
            ("frostyard/tool", None): {"tag_name": "v0.10.0", "assets": [asset("tool_0.10.0_linux_amd64.tar.gz", new)]},
            ("frostyard/tool", "v0.9.0"): {"tag_name": "v0.9.0", "assets": [asset("tool_0.9.0_linux_amd64.tar.gz", old)]},
        }
        gh = FakeGh(releases, {"tool_0.10.0_linux_amd64.tar.gz": new})
        git = FakeGit()
        result = self.run_item(self.bumper(gh, git=git), path, "formula")
        self.assertEqual(result.status, "verified")
        self.assertEqual((result.current, result.latest), ("0.9.0", "0.10.0"))
        self.assertIn(("checkout", "--force", "main"), git.calls)
        self.assertIn(("reset", "--hard", "main"), git.calls)


class FailureTests(BumpTestCase):
    """Every check must fail closed."""

    def test_unmappable_sha256_is_an_error(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text.replace(bc.cask_hashes(text)[0], "c" * 64, 1))
        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertIn("cannot map sha256", str(raised.exception))

    def test_digest_mismatch_is_an_error(self) -> None:
        text, releases, blobs, new_payload = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        new_payload["assets"][0]["digest"] = "sha256:" + "d" * 64
        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertIn("differs from release digest", str(raised.exception))

    def test_checksums_mismatch_is_an_error(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        blobs["checksums.txt"] = b"e" * 64 + b"  chairlift_0.11.2_linux_amd64.tar.gz\n"
        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertIn("checksums.txt", str(raised.exception))

    def test_attestation_failure_is_an_error(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs, fail_attestation={"chairlift_0.11.2_linux_amd64.tar.gz"})
        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(self.bumper(gh), path, "cask")
        self.assertIn("attestation", str(raised.exception))

    def test_wrongly_nested_wrapper_stops_bump_before_style(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture(
            "0.10.1", "0.11.2", arm64_wrapper_path="./debug/data/chairlift-wrapper.sh"
        )
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)
        git = FakeGit()
        bumper = self.bumper(gh, dry_run=False, git=git)
        style_calls = []
        bumper.style = style_calls.append

        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(bumper, path, "cask")
        self.assertEqual(
            str(raised.exception),
            "chairlift_0.11.2_linux_arm64.tar.gz does not contain data/chairlift-wrapper.sh",
        )
        self.assertEqual(style_calls, [])
        self.assertEqual(git.calls, [])
        self.assertEqual(gh.created_prs, [])
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_missing_artifact_in_tarball_is_an_error(self) -> None:
        wrapper = {"data/chairlift-wrapper.sh": b"wrapper"}
        data = {**wrapper, "data/org.frostyard.ChairLift.desktop": b"desktop"}
        old_amd64 = make_tarball({"chairlift": b"old-amd64", **data})
        old_arm64 = make_tarball({"chairlift": b"old-arm64", **data})
        new_amd64 = make_tarball({"chairlift": b"new-amd64", **wrapper})
        new_arm64 = make_tarball({"chairlift": b"new-arm64", **data})
        text = CHAIRLIFT_TEMPLATE.format(
            version="0.10.1",
            amd64=digest(old_amd64).split(":")[1],
            arm64=digest(old_arm64).split(":")[1],
        )
        path = self.write("chairlift", text)
        releases = {
            ("frostyard/chairlift", None): {
                "tag_name": "v0.11.2",
                "assets": [
                    asset("chairlift_0.11.2_linux_amd64.tar.gz", new_amd64),
                    asset("chairlift_0.11.2_linux_arm64.tar.gz", new_arm64),
                ],
            },
            ("frostyard/chairlift", "v0.10.1"): {
                "tag_name": "v0.10.1",
                "assets": [
                    asset("chairlift_0.10.1_linux_amd64.tar.gz", old_amd64),
                    asset("chairlift_0.10.1_linux_arm64.tar.gz", old_arm64),
                ],
            },
        }
        blobs = {
            "chairlift_0.11.2_linux_amd64.tar.gz": new_amd64,
            "chairlift_0.11.2_linux_arm64.tar.gz": new_arm64,
        }
        with self.assertRaises(bc.BumpError) as raised:
            self.run_item(self.bumper(FakeGh(releases, blobs)), path, "cask")
        self.assertIn("does not contain", str(raised.exception))

    def test_style_failure_restores_the_file(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)

        def failing_style(_path: Path) -> None:
            raise bc.BumpError("brew style failed: offense")

        bumper = self.bumper(FakeGh(releases, blobs))
        bumper.style = failing_style
        with self.assertRaises(bc.BumpError):
            self.run_item(bumper, path, "cask")
        self.assertEqual(path.read_text(encoding="utf-8"), text)


class PullRequestTests(BumpTestCase):
    """Real (non-dry) runs must branch, push, and open one PR into the base ref."""

    def test_opens_one_pr_into_the_base_ref(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)
        git = FakeGit()
        result = self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
        self.assertEqual(result.status, "bumped")
        self.assertEqual(len(gh.created_prs), 1)
        pr = gh.created_prs[0]
        self.assertEqual(pr["base"], "main")
        self.assertEqual(pr["head"], "bump/chairlift-0.11.2")
        self.assertEqual(pr["title"], "fix(cask): bump chairlift to v0.11.2")
        self.assertIn("0.10.1", pr["body"])
        self.assertIn(("attest", "frostyard/chairlift", "chairlift_0.11.2_linux_amd64.tar.gz", "v0.11.2"), gh.calls)
        joined = [" ".join(call) for call in git.calls]
        self.assertTrue(any("push --set-upstream origin bump/chairlift-0.11.2" in call for call in joined))
        pushes = [call for call in joined if call.startswith("push")]
        self.assertEqual(len(pushes), 1)
        self.assertNotIn("--force", pushes[0])

    def test_two_stale_items_branch_from_the_start_ref(self) -> None:
        releases: dict = {}
        blobs: dict = {}
        paths = {}
        for name in ("alpha", "beta"):
            text, item_releases, item_blobs = self.generic_fixture(name, "0.1.0", "0.2.0")
            paths[name] = self.write(name, text)
            releases.update(item_releases)
            blobs.update(item_blobs)
        gh = FakeGh(releases, blobs)
        git = FakeGit()
        bumper = self.bumper(gh, dry_run=False, git=git)
        first = self.run_item(bumper, paths["alpha"], "cask")
        second = self.run_item(bumper, paths["beta"], "cask")
        self.assertEqual((first.status, second.status), ("bumped", "bumped"))

        # Both branches start at the tap's starting ref, not at the other branch.
        self.assertIn(("checkout", "-B", "bump/alpha-0.2.0", "main"), git.calls)
        self.assertIn(("checkout", "-B", "bump/beta-0.2.0", "main"), git.calls)
        self.assertEqual([call for call in git.calls if call[0] == "rev-parse"], [("rev-parse", "--abbrev-ref", "HEAD")])

        # The tap returns to the start ref after each item.
        self.assertEqual(git.calls.count(("checkout", "--force", "main")), 2)
        self.assertEqual(git.calls.count(("reset", "--hard", "main")), 2)
        self.assertLess(git.calls.index(("checkout", "--force", "main")), git.calls.index(("checkout", "-B", "bump/beta-0.2.0", "main")))

        # Each commit stages and commits only its own file.
        self.assertEqual([call for call in git.calls if call[0] == "add"], [("add", "Casks/alpha.rb"), ("add", "Casks/beta.rb")])
        for name in ("alpha", "beta"):
            index = git.calls.index(("add", f"Casks/{name}.rb"))
            self.assertEqual(git.calls[index + 1], ("commit", "-m", f"fix(cask): bump {name} to v0.2.0"))
        self.assertEqual([pr["head"] for pr in gh.created_prs], ["bump/alpha-0.2.0", "bump/beta-0.2.0"])
        self.assertEqual([call for call in gh.dispatched if call[1] == "pr-triage-dispatch.yml"], [
            ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "1"}),
            ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "2"}),
        ])

    def test_open_or_merged_pr_is_success_without_writes(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        branch = "bump/chairlift-0.11.2"
        for state in ("open", "merged"):
            with self.subTest(state=state):
                path = self.write("chairlift", text)
                gh = FakeGh(releases, blobs)
                git = FakeGit()
                if state == "open":
                    git.branches[f"refs/heads/{branch}"] = ("base-oid", "tree-oid")
                gh.pulls[branch] = (state, 51)
                result = self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
                self.assertFalse(result.failed)
                self.assertEqual(result.status, "pr-exists")
                self.assertEqual(result.detail, f"{branch}: PR #51 is {state}")
                self.assertEqual(gh.created_prs, [])
                self.assertEqual(gh.dispatched, [])
                self.assertFalse(any(call[0] in {"fetch", "commit", "push"} for call in git.calls))

    def test_retry_opens_pr_for_the_exact_already_pushed_bump(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)
        git = FakeGit()
        with patch.object(gh, "create_pr", side_effect=RuntimeError("temporary failure")):
            failed = self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
        self.assertEqual(failed.status, "pr-failed")
        self.assertEqual(gh.dispatched, [])
        branches = git.branches.copy()
        self.assertIn("refs/heads/bump/chairlift-0.11.2", branches)

        path.write_text(text, encoding="utf-8")  # The fake Git does not restore files.
        git.calls.clear()
        result = self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
        self.assertEqual(result.status, "bumped")
        self.assertEqual(git.branches, branches)
        self.assertFalse(any(call[0] in {"commit", "push"} for call in git.calls))
        self.assertEqual([pr["head"] for pr in gh.created_prs], ["bump/chairlift-0.11.2"])
        self.assertEqual([dispatch[1] for dispatch in gh.dispatched], ["ci.yml", "tests.yml", "pr-triage-dispatch.yml"])

    def test_mismatched_orphan_fails_without_writes(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh, git = FakeGh(releases, blobs), FakeGit()
        # Obtain the expected tree by publishing a first bump in the fakes.
        self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
        branch = "bump/chairlift-0.11.2"
        ref = f"refs/heads/{branch}"
        _, tree = git.branches[ref]
        for commit in (("base-oid", "different-tree"), ("other-parent", tree), ("base-oid extra-parent", tree)):
            with self.subTest(commit=commit):
                git.branches[ref] = commit
                self.assert_publish_failure(text, releases, blobs, git, f"branch {branch} does not match")
                self.assertEqual(git.branches[ref], commit)

    def test_closed_pr_fails_without_reopening_or_creating_a_pr(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        branch = "bump/chairlift-0.11.2"
        gh = FakeGh(releases, blobs)
        gh.pulls[branch] = ("closed", 19)
        self.assert_publish_failure(text, releases, blobs, FakeGit(), f"{branch}: PR #19 is closed", gh)

    def test_pr_lookup_failure_fails_the_run(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        gh = FakeGh(releases, blobs)

        def fail_lookup(_argv):
            raise RuntimeError("HTTP 503")

        gh.find_pr = bc.GhClient(runner=fail_lookup).find_pr
        git = FakeGit()
        git.branches["refs/heads/bump/chairlift-0.11.2"] = ("base-oid", "tree-oid")
        self.assert_publish_failure(text, releases, blobs, git,
                                    "cannot look up pull requests for bump/chairlift-0.11.2", gh)

    def test_branch_lookup_failure_fails_the_run(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")

        class FailingGit(FakeGit):
            def __call__(self, argv, cwd):
                if argv[0] == "ls-remote":
                    raise RuntimeError("cannot reach origin")
                return super().__call__(argv, cwd)

        self.assert_publish_failure(text, releases, blobs, FailingGit(), "cannot check branch bump/chairlift-0.11.2")

    def assert_publish_failure(self, text, releases, blobs, git, message, gh=None):
        self.write("chairlift", text)
        gh = gh or FakeGh(releases, blobs)
        bumper = self.bumper(gh, dry_run=False, git=git)
        git.calls.clear()
        with (
            patch.object(bc, "GhClient", return_value=gh),
            patch.object(bc, "Bumper", return_value=bumper),
            patch.dict(bc.os.environ, {"GITHUB_STEP_SUMMARY": ""}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(bc.main(["--tap-dir", str(self.tap)]), 1)
        self.assertIn(message, output.getvalue())
        self.assertEqual(gh.created_prs, [])
        self.assertEqual(gh.dispatched, [])
        self.assertFalse(any(call[0] in {"commit", "push"} for call in git.calls))
        self.assertEqual(git.calls[-2:], [("checkout", "--force", "main"), ("reset", "--hard", "main")])

    def test_pr_creation_failure_reports_pr_failed(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)

        def failing_create(*_args, **_kwargs) -> str:
            raise RuntimeError("pull request create failed: GitHub Actions is not permitted to create pull requests")

        gh.create_pr = failing_create  # type: ignore[method-assign]
        result = self.run_item(self.bumper(gh, dry_run=False, git=FakeGit()), path, "cask")
        self.assertEqual(result.status, "pr-failed")
        self.assertIn("allow GitHub Actions to create pull requests", result.detail)
        self.assertTrue(result.failed)

    def test_bumped_item_dispatches_both_check_workflows(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)
        result = self.run_item(self.bumper(gh, dry_run=False, git=FakeGit()), path, "cask")
        self.assertEqual(result.status, "bumped")
        self.assertEqual([call[0] for call in gh.calls if call[0] == "dispatch"], ["dispatch", "dispatch", "dispatch"])
        self.assertEqual(
            gh.dispatched,
            [
                ("frostyard/homebrew-tap", "ci.yml", "bump/chairlift-0.11.2", {}),
                ("frostyard/homebrew-tap", "tests.yml", "bump/chairlift-0.11.2", {}),
                ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "1"}),
            ],
        )
        self.assertNotIn("PR triage did not start", result.detail)
        triage_call = ("dispatch", "frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main")
        self.assertLess(next(i for i, call in enumerate(gh.calls) if call[0] == "create_pr"),
                        gh.calls.index(triage_call))
        # The checks start on the pushed branch only after the PR exists.
        names = [call[0] for call in gh.calls]
        self.assertLess(names.index("create_pr"), names.index("dispatch"))

    def test_dispatch_failure_reports_dispatch_failed_and_restores_the_tap(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs, fail_dispatch={"ci.yml"})
        git = FakeGit()
        result = self.run_item(self.bumper(gh, dry_run=False, git=git), path, "cask")
        self.assertEqual(result.status, "dispatch-failed")
        self.assertTrue(result.failed)
        self.assertEqual((result.current, result.latest), ("0.10.1", "0.11.2"))
        self.assertIn("https://github.com/frostyard/homebrew-tap/pull/1", result.detail)
        self.assertIn("ci.yml", result.detail)
        self.assertIn("HTTP 403: Resource not accessible by integration", result.detail)
        self.assertIn("gh workflow run ci.yml --repo frostyard/homebrew-tap --ref bump/chairlift-0.11.2", result.detail)
        # A failure of the first workflow does not stop the second one.
        self.assertEqual(
            gh.dispatched,
            [
                ("frostyard/homebrew-tap", "ci.yml", "bump/chairlift-0.11.2", {}),
                ("frostyard/homebrew-tap", "tests.yml", "bump/chairlift-0.11.2", {}),
                ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "1"}),
            ],
        )
        self.assertIn(("checkout", "--force", "main"), git.calls)
        self.assertIn(("reset", "--hard", "main"), git.calls)
        self.assertEqual(git.calls.count(("checkout", "--force", "main")), 1)

    def test_triage_uses_the_base_ref(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        path = self.write("chairlift", text)
        gh = FakeGh(releases, blobs)
        result = self.run_item(self.bumper(gh, dry_run=False, base_ref="release"), path, "cask")
        self.assertEqual(result.status, "bumped")
        self.assertEqual(gh.dispatched, [
            ("frostyard/homebrew-tap", "ci.yml", "bump/chairlift-0.11.2", {}),
            ("frostyard/homebrew-tap", "tests.yml", "bump/chairlift-0.11.2", {}),
            ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "release", {"pr": "1"}),
        ])

    def test_dry_run_dispatches_nothing(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        gh = FakeGh(releases, blobs)
        result = self.run_item(self.bumper(gh), self.write("chairlift", text), "cask")
        self.assertEqual(result.status, "verified")
        self.assertEqual(gh.dispatched, [])

    def test_triage_failure_only_warns_and_restores_once(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        gh = FakeGh(releases, blobs, fail_dispatch={"pr-triage-dispatch.yml"})
        git = FakeGit()
        result = self.run_item(self.bumper(gh, dry_run=False, git=git), self.write("chairlift", text), "cask")
        self.assertEqual(result.status, "bumped")
        self.assertFalse(result.failed)
        self.assertIn("HTTP 403: Resource not accessible by integration", result.detail)
        self.assertIn("gh workflow run pr-triage-dispatch.yml --repo frostyard/homebrew-tap --ref main -f pr=1", result.detail)
        self.assertIn("::warning::chairlift: PR triage did not start", self.output)
        self.assertEqual(git.calls.count(("checkout", "--force", "main")), 1)

    def test_triage_failure_does_not_stop_the_next_item(self) -> None:
        releases, blobs, paths = {}, {}, []
        for name in ("alpha", "beta"):
            text, item_releases, item_blobs = self.generic_fixture(name, "0.1.0", "0.2.0")
            paths.append(self.write(name, text))
            releases.update(item_releases)
            blobs.update(item_blobs)
        gh = FakeGh(releases, blobs, fail_dispatch={"pr-triage-dispatch.yml"})
        bumper = self.bumper(gh, dry_run=False)
        results = [self.run_item(bumper, path, "cask") for path in paths]
        self.assertEqual([result.status for result in results], ["bumped", "bumped"])
        self.assertEqual([call for call in gh.dispatched if call[1] == "pr-triage-dispatch.yml"], [
            ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "1"}),
            ("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "2"}),
        ])

    def test_unreadable_pr_number_only_warns(self) -> None:
        text, releases, blobs, _ = self.chairlift_fixture("0.10.1", "0.11.2")
        gh = FakeGh(releases, blobs)
        gh.create_pr = lambda *_args: "https://github.com/frostyard/homebrew-tap/pull/abc"
        result = self.run_item(self.bumper(gh, dry_run=False), self.write("chairlift", text), "cask")
        self.assertEqual(result.status, "bumped")
        self.assertEqual(gh.dispatched, [
            ("frostyard/homebrew-tap", "ci.yml", "bump/chairlift-0.11.2", {}),
            ("frostyard/homebrew-tap", "tests.yml", "bump/chairlift-0.11.2", {}),
        ])
        self.assertIn("cannot read the PR number", result.detail)
        self.assertIn("cannot read the PR number", self.output)

    def test_pr_number(self) -> None:
        prefix = "https://github.com/frostyard/homebrew-tap/pull/"
        for url, expected in [
            (prefix + "12", "12"), (prefix + "0", None), (prefix + "007", None),
            (prefix + "12/files", None), (prefix + "abc", None), ("", None),
            (prefix + "12\n", "12"),
        ]:
            with self.subTest(url=url):
                self.assertEqual(bc.pr_number(url), expected)

    def test_summary_table_lists_every_item(self) -> None:
        table = bc.summary_table(
            [
                bc.ItemResult(item="chairlift", status="current", current="0.11.2", latest="0.11.2"),
                bc.ItemResult(item="nsl", status="release-hook", detail="generated on release"),
            ]
        )
        self.assertIn("| Item | Status |", table)
        self.assertIn("`chairlift` | current", table)
        self.assertIn("`nsl` | release-hook", table)
        self.assertNotIn("| error |", table)


class GhClientTests(BumpTestCase):
    """The gh layer builds the exact verification command."""

    def test_attestation_is_pinned_to_the_release_tag(self) -> None:
        calls: list[list[str]] = []
        gh = bc.GhClient(runner=lambda argv: calls.append(argv) or "")
        path = self.tap / "asset.tar.gz"
        path.write_bytes(b"x")
        gh.verify_attestation(path, "frostyard/chairlift", "v0.11.2")
        self.assertEqual(
            calls,
            [
                [
                    "gh",
                    "attestation",
                    "verify",
                    str(path),
                    "--repo",
                    "frostyard/chairlift",
                    "--source-ref",
                    "refs/tags/v0.11.2",
                ]
            ],
        )

    def test_attestation_failure_raises_bump_error(self) -> None:
        def runner(_argv: list[str]) -> str:
            raise RuntimeError("no attestations found")

        path = self.tap / "asset.tar.gz"
        path.write_bytes(b"x")
        with self.assertRaises(bc.BumpError) as raised:
            bc.GhClient(runner=runner).verify_attestation(path, "frostyard/chairlift", "v0.11.2")
        self.assertIn("attestation", str(raised.exception))

    def test_find_pr_checks_all_pages_for_this_repositorys_branch(self) -> None:
        slug, branch = "frostyard/homebrew-tap", "bump/x-1.0.0"

        def pull(number, state, merged_at=None, repo=slug):
            return {"head": {"ref": branch, "repo": {"full_name": repo}},
                    "number": number, "state": state, "merged_at": merged_at}

        cases = (
            ([[pull(1, "closed")]], ("closed", 1)),
            ([[pull(1, "closed"), pull(2, "closed", "2026-12-31T00:00:00Z")]], ("merged", 2)),
            ([[pull(1, "closed")], [pull(2, "open")]], ("open", 2)),
            ([[pull(1, "open", repo="frostyard/other-tap")]], None),
            ([[]], None),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                calls = []
                gh = bc.GhClient(runner=lambda argv: calls.append(argv) or json.dumps(payload))
                self.assertEqual(gh.find_pr(slug, branch), expected)
                self.assertEqual(calls, [["gh", "api", "--method", "GET", "--paginate", "--slurp",
                                          f"repos/{slug}/pulls", "-f", f"head=frostyard:{branch}", "-f", "state=all"]])

    def test_find_pr_refuses_invalid_responses(self) -> None:
        for payload in ("", "not JSON", "{}", "[]", "[[{}]]"):
            with self.subTest(payload=payload), self.assertRaisesRegex(bc.BumpError, "cannot look up pull requests"):
                bc.GhClient(runner=lambda _argv: payload).find_pr("frostyard/homebrew-tap", "bump/x-1.0.0")

    def test_dispatch_workflow_builds_the_exact_command(self) -> None:
        calls: list[list[str]] = []
        gh = bc.GhClient(runner=lambda argv: calls.append(argv) or "")
        gh.dispatch_workflow("frostyard/homebrew-tap", "ci.yml", "bump/x-1.0.0")
        self.assertEqual(
            calls,
            [["gh", "workflow", "run", "ci.yml", "--repo", "frostyard/homebrew-tap", "--ref", "bump/x-1.0.0"]],
        )

    def test_dispatch_workflow_with_inputs_builds_the_exact_command(self) -> None:
        calls: list[list[str]] = []
        gh = bc.GhClient(runner=lambda argv: calls.append(argv) or "")
        gh.dispatch_workflow("frostyard/homebrew-tap", "pr-triage-dispatch.yml", "main", {"pr": "12"})
        self.assertEqual(calls, [["gh", "workflow", "run", "pr-triage-dispatch.yml", "--repo",
                                 "frostyard/homebrew-tap", "--ref", "main", "-f", "pr=12"]])

    def test_dispatch_workflow_lets_runtime_error_through(self) -> None:
        def runner(_argv: list[str]) -> str:
            raise RuntimeError("HTTP 403: Resource not accessible by integration")

        with self.assertRaises(RuntimeError) as raised:
            bc.GhClient(runner=runner).dispatch_workflow("frostyard/homebrew-tap", "ci.yml", "bump/x-1.0.0")
        self.assertIn("403", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
