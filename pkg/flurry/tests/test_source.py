import dataclasses
import os
import tempfile
import unittest
from pathlib import Path

from flurry.process import FlurryError, Runner
from flurry.source import parse_source


class SourceTests(unittest.TestCase):
    def test_transports_share_full_repository_identity(self):
        sources = [parse_source(value, Path.cwd()) for value in (
            "github:Owner/Repo", "git+https://github.com/owner/repo.git",
            "git+ssh://git@github.com/owner/repo.git", "git@github.com:Owner/Repo.git",
            "git+https://github.com:443/Owner/Repo.git", "git+ssh://git@github.com:22/Owner/Repo.git",
        )]
        self.assertEqual({source.repository_id for source in sources}, {"github.com/owner/repo"})
        self.assertNotEqual(sources[0].repository_id, parse_source("github:other/repo", Path.cwd()).repository_id)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            sources[0].ref = "main"

    def test_gitlab_attribute_set_and_subdirectory(self):
        source = parse_source({"type": "gitlab", "owner": "group/subgroup", "repo": "project", "host": "gitlab.example", "ref": "stable", "dir": "nix/flake", "flake": False}, Path.cwd())
        self.assertEqual(source.repository_id, "gitlab.example/group/subgroup/project")
        self.assertEqual(source.project, "group/subgroup/project")
        self.assertFalse(source.flake)
        self.assertEqual(source.directory, "nix/flake")
        self.assertEqual(source.ref, "stable")
        self.assertEqual(parse_source(source.url, Path.cwd()), dataclasses.replace(source, flake=True))

    def test_file_source_resolves_relative_path(self):
        source = parse_source("git+file:dependency?ref=main", Path.cwd())
        self.assertEqual(source.repository_id, (Path.cwd() / "dependency").resolve().as_uri())
        self.assertEqual(source.clone_url, source.repository_id)

    def test_raw_local_git_origins_match_file_uris_including_relative_spaces(self):
        with tempfile.TemporaryDirectory(prefix="flurry-source-") as temporary:
            base = Path(temporary)
            path = base / "bare remote.git"
            runner = Runner(dict(os.environ), 30)
            runner.run(["git", "init", "--bare", str(path)], None)
            expected = parse_source("git+" + path.as_uri(), base)
            self.assertEqual(parse_source(str(path), base), expected)
            self.assertEqual(parse_source("./bare remote.git", base), expected)
            self.assertIsNone(parse_source("path:" + path.as_uri(), base))
            self.assertIsNone(parse_source({"type": "path", "path": str(path)}, base))

    def test_percent_encoded_project_identity_round_trips(self):
        for value in ("git+https://example.com/group/name%252F.git", "git+ssh://git@example.com/group/name%252F.git"):
            source = parse_source(value, Path.cwd())
            self.assertEqual(parse_source(source.url, Path.cwd()), source)

    def test_pinned_references_preserve_subdirectory_and_fetch_endpoint(self):
        revision = "a" * 40
        base = Path.cwd()
        hosted = parse_source("github:NixOS/nixpkgs/nixos-unstable?dir=with%20spaces", base)
        self.assertEqual(hosted.at_revision(revision), f"github:nixos/nixpkgs?dir=with%20spaces&rev={revision}")
        git = parse_source("git+https://example.com/team/flake?ref=dev+topic&dir=with%20spaces", base)
        self.assertEqual(git.ref, "dev+topic")
        self.assertEqual(git.at_revision(revision),
                         f"git+https://example.com/team/flake?ref=dev%2Btopic&dir=with%20spaces&rev={revision}")
        self.assertEqual(git.clone_url, "https://example.com/team/flake.git")

    def test_revision_is_not_branch_and_dir_is_not_identity(self):
        revision = "a" * 40
        source = parse_source(f"github:owner/repo/{revision}?dir=flake", Path.cwd())
        self.assertEqual(source.rev, revision)
        self.assertIsNone(source.ref)
        self.assertEqual(source.repository_id, "github.com/owner/repo")

    def test_known_unsupported_sources_are_explicit(self):
        for value in ("path:../dependency", {"type": "tarball", "url": "https://example.com/archive.tar.gz"}):
            with self.subTest(value=value):
                self.assertIsNone(parse_source(value, Path.cwd()))

    def test_sources_nix_fetches_without_git_are_not_providers(self):
        # Reproduced on 0.1.0: these URL forms failed discovery with "Unsupported source URL scheme".
        for value in (
            "file+https://example.com/data.json", "file+http://example.com/data.json", "file+file:///tmp/data.json",
            "tarball+https://example.com/archive.tar.gz", "tarball+http://example.com/archive", "tarball+file:///tmp/archive.tar",
            "hg+https://example.com/repository", "hg+ssh://example.com/repository", "hg+http://example.com/r", "hg+file:///tmp/r",
            {"type": "file", "url": "https://example.com/data.json"}, {"type": "hg", "url": "https://example.com/repository"},
            {"url": "file+https://example.com/data.json", "flake": False}, "sourcehut:~owner/repository",
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_source(value, Path.cwd()))

    def test_credentials_are_refused_in_any_url_and_never_echoed(self):
        for value in ("tarball+https://user:MOCK@example.com/archive.tar.gz", "file+https://MOCK@example.com/data.json",
                      "hg+ssh://hg:MOCK@example.com/repository", "git+ssh://git:MOCK@example.com/repo.git",
                      "https://user:MOCK@example.com/repo.git", "http://MOCK@example.com/archive.tar.gz",
                      {"type": "git", "url": "ssh://git:MOCK@example.com/repo.git"}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(FlurryError, "Credentials in source URLs are forbidden") as refusal:
                    parse_source(value, Path.cwd())
                self.assertNotIn("MOCK", str(refusal.exception))
        # Not URLs with credentials: a user name alone over SSH, an attribute set Flurry never reads, a path that starts with "//".
        for value in ("hg+ssh://hg@example.com/repository", {"type": "tarball", "url": "https://user:MOCK@example.com/archive.tar.gz"},
                      "//account:name@directory/flake"):
            with self.subTest(value=value):
                self.assertIsNone(parse_source(value, Path.cwd()))

    def test_a_password_with_a_space_is_refused_without_being_echoed(self):
        # Git reads "secret phrase" as the password of such a remote URL; reproduced leaking through the source label.
        for value in ("https://fixture:secret phrase@forge.example/owner/repo", "ssh://git:secret phrase@forge.example/owner/repo",
                      {"type": "git", "url": "https://fixture:secret phrase@forge.example/owner/repo"}):
            with self.subTest(value=value):
                with self.assertRaises(FlurryError) as refusal:
                    parse_source(value, Path.cwd())
                self.assertNotIn("secret", str(refusal.exception))
                self.assertNotIn("phrase", str(refusal.exception))
                self.assertIn("forge.example/owner/repo", str(refusal.exception))

    def test_a_source_label_cannot_steer_the_terminal(self):
        with self.assertRaises(FlurryError) as refusal:
            parse_source("github:owner/repo\x1b[2J\x9b0m", Path.cwd())
        self.assertNotIn("\x1b", str(refusal.exception))
        self.assertNotIn("\x9b", str(refusal.exception))
        self.assertIn("source github:owner/repo\\x1b[2J\\x9b0m: ", str(refusal.exception))

    def test_refusals_name_the_source_and_the_offending_part_without_credentials(self):
        for value, expected in (
            ("ftp://example.com/repo", ("source ftp://example.com/repo: ", "scheme 'ftp'")),
            ("github:owner/repo?ref=main&depth=1", ("source github:owner/repo?ref=main&depth=1: ", "parameter: depth")),
            ("github:owner/repo?dir=../escape", ("source github:owner/repo?dir=../escape: ", "'../escape'")),
            ({"type": "gitlab", "owner": "team", "repo": "tool", "ref": "bad ref"}, ("owner = 'team'", "Invalid source ref 'bad ref'")),
            ("git+https://token@example.com/repo.git", ("source git+https://[redacted]@example.com/repo.git: ", "Credentials")),
        ):
            with self.subTest(value=value):
                with self.assertRaises(FlurryError) as refusal:
                    parse_source(value, Path.cwd())
                for fragment in expected:
                    self.assertIn(fragment, str(refusal.exception))
                self.assertNotIn("token@", str(refusal.exception))

    def test_unsafe_and_malformed_sources_are_rejected(self):
        for value in (
            "nixpkgs", {"type": "indirect", "id": "nixpkgs"}, "indirect:nixpkgs",
            "--upload-pack=evil", "git+https://token@example.com/repo.git", "git+ssh://git:secret@example.com/repo.git",
            "git+https://example.com/repo.git?upload-pack=evil", "github:owner/repo?dir=../escape",
            "github:owner/repo?ref=--evil", "github:owner/repo?ref=main&ref=other", "github:owner/repo\n",
            "ftp://example.com/repo", "evil+https://example.com/repo.git",
            "github://owner/repo", "github:owner/repo/main^", "git+ssh://-oProxyCommand=evil@example.com/repo.git", "git+ssh://%0a@example.com/repo.git",
            "git+file:///tmp/repo%00", "git+file:///tmp/repo%0a",
            "git+https://[bad/repo.git", "git+https://example.com/repo.git?ref=main%00", {"type": "github", "owner": "owner", "repo": "repo", "rfe": "main"},
            "git+https://example.com/repo%0a.git", "github:owner/repo?rev=main", {"url": "github:owner/repo", "flake": "false"},
        ):
            with self.subTest(value=value), self.assertRaises(FlurryError):
                parse_source(value, Path.cwd())
