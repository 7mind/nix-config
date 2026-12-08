from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import re
import shlex
import tempfile
import uuid
from typing import Callable

from .clean import REFS, CleanCheckout, Context, Manifest, checkout_head, listed, physical_file, unscoped
from .process import GIT_ISOLATION, FlurryError, Runner, error_context, remote_head, shown_url

# Trial working trees are written from scratch; Git parallelises that above its own file-count threshold.
CHECKOUT_WORKERS = min(8, os.cpu_count() or 1)
GIT_OPTIONS = (*GIT_ISOLATION, '-c', 'diff.ignoreSubmodules=all')
# The same options as `git config --null --list` reports them after a repository's own settings.
LISTED_GIT_OPTIONS = b''.join(os.fsencode(key.lower()) + b'\n' + os.fsencode(value) + b'\0'
                              for key, _, value in (option.partition('=') for option in GIT_OPTIONS if option != '-c'))


@dataclass(frozen=True)
class FileState:
    path: str
    kind: str
    executable: bool
    digest: str


def changed_files(expected: tuple[FileState, ...], observed: tuple[FileState, ...]) -> str:
    """The paths whose recorded state differs between two captures."""
    before, after = ({item.path: item for item in files} for files in (expected, observed))
    return listed(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


@dataclass(frozen=True)
class Snapshot:
    head: str
    branch: str
    index_tree: str
    worktree_patch: bytes
    untracked_tree: str
    untracked: tuple[str, ...]
    files: tuple[FileState, ...]
    flags: bytes
    stashes: bytes
    config: bytes
    identity: tuple[tuple[str, str], ...]

    def same_checkout(self, other: Snapshot) -> bool:
        fields = ('head', 'branch', 'index_tree', 'worktree_patch', 'untracked_tree', 'untracked', 'files', 'flags')
        return all(getattr(self, field) == getattr(other, field) for field in fields)

    def differences(self, observed: Snapshot, *, checkout_only: bool = False) -> str:
        """What a later capture shows that this one does not, for an error message."""
        parts = []
        if self.head != observed.head:
            parts.append(f'HEAD moved from {self.head} to {observed.head}')
        if self.branch != observed.branch:
            parts.append(f'branch changed from {self.branch} to {observed.branch}')
        if self.index_tree != observed.index_tree:
            parts.append('staged changes differ')
        if self.worktree_patch != observed.worktree_patch:
            parts.append('unstaged changes differ')
        if self.untracked != observed.untracked or self.untracked_tree != observed.untracked_tree:
            names = set(self.untracked).symmetric_difference(observed.untracked)
            parts.append('untracked files appeared or vanished: ' + listed(names) if names else 'untracked file contents differ')
        if self.files != observed.files:
            parts.append('files differ: ' + changed_files(self.files, observed.files))
        if self.flags != observed.flags:
            parts.append('index flags differ')
        if not checkout_only:
            if self.stashes != observed.stashes:
                parts.append('stash entries differ')
            if self.config != observed.config:
                parts.append('Git configuration differs')
            if self.identity != observed.identity:
                parts.append('author/committer identity differs')
        return '; '.join(parts) or 'no difference found'

    def to_dict(self) -> dict:
        result = asdict(self)
        for field in ('worktree_patch', 'flags', 'stashes'):
            result[field] = getattr(self, field).hex()
        result['config'] = hashlib.sha256(self.config).hexdigest()
        return result


@dataclass
class Prepared:
    repo: Path
    trial: Path
    original: Snapshot | CleanCheckout
    head: str
    baseline: str
    branch: str
    remote: str
    remote_url: str
    remaining_stash: str
    marker: str
    dirty_mode: str
    restored: Snapshot | None = None
    clean_trial: CleanCheckout | None = None
    pristine: Snapshot | None = None
    source_witness: CleanCheckout | None = None
    lock_state: tuple[bytes, bytes, bytes | None] | None = None


@dataclass
class Recovery:
    prepared: Prepared
    stash_ref: str
    remaining_ref: str
    prepared_ref: str
    original_stash: str
    promoted: Snapshot | None
    phase: str

    def to_dict(self) -> dict:
        return {
            'repo': str(self.prepared.repo), 'trial': str(self.prepared.trial),
            'original': self.prepared.original.to_dict(),
            'prepared_head': self.prepared.head, 'marker': self.prepared.marker,
            'dirty_mode': self.prepared.dirty_mode,
            'stash_ref': self.stash_ref, 'remaining_ref': self.remaining_ref,
            'prepared_ref': self.prepared_ref,
            'original_stash': self.original_stash, 'phase': self.phase,
            'promoted': None if self.promoted is None else self.promoted.to_dict(),
        }


class PromotionError(FlurryError):
    def __init__(self, message: str, recovery: Recovery):
        super().__init__(message)
        self.recovery = recovery


class Git:
    def __init__(self, runner: Runner):
        self.runner = runner

    def _git(self, repo: Path, *args: str, input_data: bytes | None = None,
             env: dict[str, str] | None = None, check: bool = True) -> bytes:
        return self.runner.call(['git', '-C', str(repo), *GIT_OPTIONS, *args],
                                None, input_data, {} if env is None else env, check).stdout

    def _text(self, repo: Path, *args: str, **kwargs) -> str:
        return self._git(repo, *args, **kwargs).decode(errors='surrogateescape').strip()

    def _answers(self, repo: Path, *args: str) -> bool:
        """A Git query that answers by exit status: 0 yes, 1 no; any other status is an error."""
        return self.runner.git_status(repo, *args, allowed=(0, 1)) == 0

    @staticmethod
    def _paths(data: bytes) -> tuple[str, ...]:
        return tuple(os.fsdecode(path) for path in data.split(b'\0') if path)

    def _tree_paths(self, repo: Path, tree: str) -> tuple[str, ...]:
        return self._paths(self._git(repo, 'ls-tree', '-r', '--name-only', '-z', tree))

    def _tree_modes(self, repo: Path, tree: str) -> dict[str, bytes]:
        modes = {}
        for entry in self._git(repo, 'ls-tree', '-r', '-z', tree).split(b'\0'):
            if entry:
                metadata, path = entry.split(b'\t', 1)
                modes[os.fsdecode(path)] = metadata.split(b' ', 1)[0]
        return modes

    def _files(self, repo: Path, paths: tuple[str, ...]) -> tuple[FileState, ...]:
        result = []
        root = os.fspath(repo)
        for name in sorted(set(paths)):
            mode, digest, _ = physical_file(os.path.join(root, name))
            if mode == b'obstructed':
                raise FlurryError(f'Unsupported directory/file or tracked path obstruction: {repo / name}')
            if mode == b'missing':
                result.append(FileState(name, 'missing', False, ''))
            else:
                result.append(FileState(name, 'symlink' if mode == b'120000' else 'file', mode == b'100755', digest.hex()))
        return tuple(result)

    def _identity(self, repo: Path) -> tuple[tuple[str, str], ...]:
        raw = self._git(repo, 'config', '--null', '--get-regexp',
                        r'^(user\.(name|email|signingkey|useconfigonly)|author\.(name|email)|committer\.(name|email)|commit\.gpgsign|gpg\..*)$',
                        check=False)
        settings = [tuple(item.decode(errors='surrogateescape').split('\n', 1))
                    for item in raw.split(b'\0') if item]
        for kind in ('author', 'committer'):
            ident = self._text(repo, 'var', f'GIT_{kind.upper()}_IDENT')
            match = re.fullmatch(r'(.*) <([^<>]*)> [0-9]+ [+-][0-9]+', ident)
            if match is None:
                raise FlurryError(f'Cannot resolve the {kind} identity in {repo} (Git reports {ident!r}); set user.name and user.email')
            settings.extend([(f'{kind}.name', match[1]), (f'{kind}.email', match[2])])
        return tuple(settings)

    def _capture(self, repo: Path, scratch: Path) -> Snapshot:
        head, tree, branch = checkout_head(repo, self.runner)
        index = self._text(repo, 'write-tree')
        rows = self._git(repo, '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false', 'ls-files', '--cached', '-v', '--others', '--exclude-standard', '-z').split(b'\0')
        untracked = tuple(os.fsdecode(row[2:]) for row in rows if row.startswith(b'? '))
        flags = b''.join(row + b'\0' for row in rows if row and not row.startswith(b'? '))
        if untracked:
            for name in untracked:
                if not ((repo / name).is_file() or (repo / name).is_symlink()):
                    raise FlurryError(f'Unsupported untracked path (neither a file nor a symlink): {repo / name}')
            with tempfile.TemporaryDirectory(prefix='flurry-index-', dir=scratch) as temporary:
                env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index'), 'GIT_LITERAL_PATHSPECS': '1'}
                self._git(repo, 'read-tree', '--empty', env=env)
                self._reject_filters(repo, untracked, (), env, 'untracked snapshot')
                data = b''.join(os.fsencode(path) + b'\0' for path in untracked)
                self._git(repo, 'add', '--pathspec-from-file=-', '--pathspec-file-nul', input_data=data, env=env)
                untracked_tree = self._text(repo, 'write-tree', env=env)
        else:
            untracked_tree = hashlib.new('sha1' if len(head) == 40 else 'sha256', b'tree 0\0').hexdigest()
        paths = self._tree_paths(repo, tree) + (() if tree == index else self._tree_paths(repo, index))
        return Snapshot(
            head, branch, index,
            self._git(repo, 'diff', '--binary', '--no-ext-diff', '--no-textconv'),
            untracked_tree, untracked,
            self._files(repo, paths + untracked), flags,
            self._git(repo, 'stash', 'list', '--format=%H'),
            self._git(repo, 'config', '--null', '--list'), self._identity(repo),
        )

    def _preflight_source(self, repo: Path, marker: str, witness: CleanCheckout | None) -> None:
        """Refuse a source the rehearsal cannot reproduce; a clean witness stands in for the full preflight.

        The witness reads every file: later captures run Git commands that consult attributes, and
        only unchanged attribute files are known to be inert.
        """
        if witness is None:
            self._preflight(repo, (marker,))
        elif (reason := witness.difference(repo, self.runner)) is not None:
            raise FlurryError(f'Source changed during rehearsal: {repo}: {reason}')

    def _checked_capture(self, repo: Path, scratch: Path, witness: CleanCheckout | None) -> Snapshot:
        snapshot = self._capture(repo, scratch)
        if witness is not None:
            files = tuple(FileState(name, 'symlink' if mode == b'120000' else 'file', mode == b'100755', witness.physical[name].hex())
                          for name, (mode, _) in sorted(witness.manifest.entries.items()))
            flags = b''.join(b'H ' + name + b'\0' for name in sorted(map(os.fsencode, witness.manifest.entries)))
            reasons = [reason for changed, reason in (
                (snapshot.head != witness.head, f'HEAD moved from {witness.head} to {snapshot.head}'),
                (snapshot.branch != witness.branch, f'branch changed from {witness.branch} to {snapshot.branch}'),
                (snapshot.index_tree != witness.tree, 'staged changes appeared'),
                (bool(snapshot.untracked), 'untracked files appeared: ' + listed(snapshot.untracked)),
                (bool(snapshot.worktree_patch), 'unstaged changes appeared'),
                (snapshot.stashes != witness.stashes, 'stash entries differ'),
                (snapshot.files != files, 'files differ: ' + changed_files(files, snapshot.files)),
                (snapshot.flags != flags, 'index flags differ'),
                (snapshot.config != unscoped(witness.context.config) + LISTED_GIT_OPTIONS, 'Git configuration differs'),
                (dict(snapshot.identity) != dict(witness.context.identity), 'author/committer identity differs'),
            ) if changed]
            reason = '; '.join(reasons) or witness.difference(repo, self.runner)
            if reason:
                raise FlurryError(f'Source changed during rehearsal: {repo}: {reason}')
        return snapshot

    def _no_gitlinks(self, repo: Path, tree: str) -> None:
        gitlinks = [path for path, mode in self._tree_modes(repo, tree).items() if mode == b'160000']
        if gitlinks:
            raise FlurryError(f'Gitlink-bearing parent repositories are unsupported: {repo} pins submodules at {listed(gitlinks)} in {tree}')

    def _reject_filters(self, repo: Path, paths: tuple[str, ...], view: tuple[str, ...],
                        env: dict[str, str], context: str) -> None:
        if not paths:
            return
        reserved = self._text(repo, 'config', '--name-only', '--get-regexp',
                              r'^filter\.(unset|unspecified)\.', check=False)
        data = b''.join(os.fsencode(path) + b'\0' for path in paths)
        records = self._git(repo, 'check-attr', '--stdin', '-z', *view, 'filter',
                            input_data=data, env=env).split(b'\0')
        if records.pop() != b'' or len(records) != len(paths) * 3:
            raise FlurryError(f'Malformed filter attribute response: {repo}')
        for offset, path in enumerate(paths):
            reported, attribute, value = records[offset * 3:offset * 3 + 3]
            if reported != os.fsencode(path) or attribute != b'filter':
                raise FlurryError(f'Malformed filter attribute response: {repo}')
            if value in (b'unspecified', b'unset'):
                if any(key.startswith(f'filter.{os.fsdecode(value)}.') for key in reserved.splitlines()):
                    raise FlurryError(f'Ambiguous reserved Git filter name {os.fsdecode(value)!r}: {repo}')
                continue
            raise FlurryError(f'Git filter {os.fsdecode(value)!r} applies to {path!r} ({context}) in {repo}; clean/smudge transformations are unsupported')

    def _filter_views(self, repo: Path, paths: tuple[str, ...]) -> None:
        for view, context in (((), 'working tree'), (('--cached',), 'index'),
                              (('--source=HEAD',), 'HEAD')):
            self._reject_filters(repo, paths, view, {}, context)

    def _uncaptured_attributes(self, repo: Path, paths: tuple[str, ...], captured: set[str]) -> None:
        attributes = {'.gitattributes'}
        directories: set[str] = set()
        for path in paths:
            parent = path.rpartition('/')[0]
            while parent and parent not in directories:
                directories.add(parent)
                attributes.add(parent + '/.gitattributes')
                parent = parent.rpartition('/')[0]
        for name in sorted(attributes - captured):
            path = repo / name
            if path.exists() or path.is_symlink():
                raise FlurryError(f'Uncaptured Git attribute file cannot be reproduced safely in the rehearsal: {path}')

    def _attributes_file(self, repo: Path) -> Path:
        configured = self._text(repo, 'config', '--path', '--get', 'core.attributesFile', check=False)
        if configured:
            path = Path(configured)
            return (path if path.is_absolute() else repo / path).resolve()
        directory = self.runner.environment.get('XDG_CONFIG_HOME')
        if not directory:
            home = self.runner.environment.get('HOME')
            if not home:
                raise FlurryError('Cannot resolve global Git attributes without HOME or XDG_CONFIG_HOME')
            directory = str(Path(home) / '.config')
        return (Path(directory) / 'git' / 'attributes').resolve()

    def _tree_filters(self, prepared: Prepared, tree: str) -> None:
        paths = tuple(sorted({item.path for item in prepared.original.files}
                             | set(self._tree_paths(prepared.trial, tree))
                             | {prepared.marker, 'flake.lock'}))
        self._uncaptured_attributes(prepared.repo, paths, {item.path for item in prepared.original.files})
        self._filter_views(prepared.repo, paths)
        objects = self._text(prepared.trial, 'rev-parse', '--path-format=absolute', '--git-path', 'objects')
        # Inspect fetched objects under the source's attribute configuration without importing them.
        self._reject_filters(prepared.repo, paths, (f'--source={tree}',),
                             {'GIT_OBJECT_DIRECTORY': objects}, 'prepared tree')
        self._reject_filters(prepared.trial, paths, (f'--source={tree}',), {}, 'rehearsal tree')

    def _preflight(self, repo: Path, extra_paths: tuple[str, ...]) -> None:
        if not self._answers(repo, 'symbolic-ref', '--quiet', 'HEAD'):
            raise FlurryError(f'Detached HEAD in {repo}; check out a branch')
        gitdir = Path(self._text(repo, 'rev-parse', '--absolute-git-dir'))
        for name in ('rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'sequencer', 'BISECT_LOG', 'index.lock'):
            if (gitdir / name).exists():
                raise FlurryError(f'Existing Git operation in {repo} ({gitdir / name} exists); finish or abort it first')
        unmerged = {os.fsdecode(entry.partition(b'\t')[2]) for entry in self._git(repo, 'ls-files', '--unmerged', '-z').split(b'\0') if entry}
        if unmerged:
            raise FlurryError(f'Unmerged index in {repo}; resolve the conflicts in {listed(unmerged)}')
        if self._text(repo, 'config', '--bool', 'core.sparseCheckout', check=False) == 'true':
            raise FlurryError(f'Sparse checkout is unsupported: {repo}')
        flagged = [os.fsdecode(entry[2:]) for entry in self._git(repo, 'ls-files', '-v', '-z').split(b'\0')
                   if entry and (chr(entry[0]).islower() or entry.startswith(b'S'))]
        if flagged:
            raise FlurryError(f'Special index flags in {repo}; clear assume-unchanged/skip-worktree on {listed(flagged)}')
        index = self._text(repo, 'write-tree')
        index_modes = self._tree_modes(repo, index)
        intent_paths = sorted(set(self._paths(self._git(repo, 'ls-files', '-z'))) - index_modes.keys())
        if intent_paths:
            command = ['git', '--literal-pathspecs', '-C', str(repo)]
            stage = shlex.join([*command, 'add', '--', *intent_paths])
            unstage = shlex.join([*command, 'reset', '--', *intent_paths])
            raise FlurryError(
                f'Intent-to-add entries in {repo}.\n'
                f'Stage current contents:\n  {stage}\n'
                f'Or unstage (keep working files):\n  {unstage}'
            )
        head_modes = self._tree_modes(repo, 'HEAD')
        gitlinks = {path for modes in (head_modes, index_modes) for path, mode in modes.items() if mode == b'160000'}
        if gitlinks:
            raise FlurryError(f'Gitlink-bearing parent repositories are unsupported: {repo} pins submodules at {listed(gitlinks)}')
        root = os.fspath(repo)
        directories: set[str] = set()
        for name in sorted(head_modes.keys() | index_modes.keys()):
            path = os.path.join(root, name)
            if os.path.isdir(path) and not os.path.islink(path):
                raise FlurryError(f'Directory obstructs original tracked path: {repo / name}')
            parent = name.rpartition('/')[0]
            while parent and parent not in directories:
                directories.add(parent)
                parent = parent.rpartition('/')[0]
        for name in sorted(directories):
            path = os.path.join(root, name)
            if os.path.islink(path) or (os.path.exists(path) and not os.path.isdir(path)):
                raise FlurryError(f'Physical path obstructs original tracked tree: {repo / name}')
        for name in self._paths(self._git(repo, 'diff', '--cached', '--no-renames', '--name-only', '--diff-filter=D', '-z', 'HEAD')):
            path = repo / name
            if (path.exists() or path.is_symlink()) and self._answers(repo, 'check-ignore', '--quiet', '--no-index', '--', name):
                raise FlurryError(f'Ignored replacement of staged-deleted path: {path}')
        paths = tuple(sorted(head_modes.keys() | index_modes.keys()
                             | set(self._paths(self._git(repo, 'ls-files', '--others', '--exclude-standard', '-z')))
                             | set(extra_paths) | {'flake.lock'}))
        self._uncaptured_attributes(repo, paths, set(paths))
        self._filter_views(repo, paths)
        autocrlf = self._text(repo, 'config', 'core.autocrlf', check=False)
        if autocrlf not in ('', 'false'):
            raise FlurryError(f'Git EOL conversion may be lossy; core.autocrlf={autocrlf} is unsupported: {repo}')
        attributes = Path(self._text(repo, 'rev-parse', '--git-path', 'info/attributes'))
        if not attributes.is_absolute():
            attributes = repo / attributes
        if attributes.exists() and attributes.read_bytes().strip():
            raise FlurryError(f'Source-only attributes are unsupported because the rehearsal cannot see them: {attributes}')

    def _commit(self, prepared: Prepared, message: str, *, lock_only: bool = False) -> None:
        hooks = self.runner.git_path(prepared.repo, '--git-path', 'hooks')
        before = self._capture(prepared.trial, prepared.trial.parent)
        if lock_only:
            delta = self._paths(self._git(prepared.trial, 'diff-tree', '--no-renames', '--name-only', '-r', '-z', prepared.head, before.index_tree))
            if delta != ('flake.lock',) or before.worktree_patch or before.untracked or before.head != prepared.head:
                found = '; '.join(part for part in (
                    f'staged paths: {listed(delta)}' if delta != ('flake.lock',) else '',
                    'unstaged changes' if before.worktree_patch else '',
                    f'untracked files: {listed(before.untracked)}' if before.untracked else '',
                    f'HEAD moved from {prepared.head} to {before.head}' if before.head != prepared.head else '',
                ) if part)
                raise FlurryError(f'Lock commit would change paths other than the validated flake.lock in {prepared.trial} ({found})')
            self._unchanged_lock(prepared)
        with error_context(f'commit hooks or Git refused the commit in the rehearsal {prepared.trial}'):
            self._git(prepared.trial, '-c', f'core.hooksPath={hooks}', 'commit', '-m', message,
                      env={'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'})
        changed = f'Commit hooks ({hooks}) changed the prepared candidate; inspect retained trial: {prepared.trial}'
        parents = self._text(prepared.trial, 'rev-list', '--parents', '--max-count=1', 'HEAD').split()
        if len(parents) != 2 or parents[1] != before.head or self._text(prepared.trial, 'rev-parse', 'HEAD^{tree}') != before.index_tree:
            raise FlurryError(f'{changed}: the commit is not the planned tree on the planned parent')
        # Check raw contents/configuration before snapshotting can invoke attribute machinery.
        untracked = self._paths(self._git(prepared.trial, 'ls-files', '--others', '--exclude-standard', '-z'))
        paths = tuple(item.path for item in before.files) + untracked
        if self._text(prepared.trial, 'write-tree') != before.index_tree:
            raise FlurryError(f'{changed}: the index differs from the committed tree')
        if self._git(prepared.trial, 'config', '--null', '--list') != before.config:
            raise FlurryError(f'{changed}: the Git configuration differs')
        files = self._files(prepared.trial, paths)
        if files != before.files:
            raise FlurryError(f'{changed}: files differ: {changed_files(before.files, files)}')
        after = self._capture(prepared.trial, prepared.trial.parent)
        # Raw files above retain deleted HEAD paths that the new snapshot no longer lists.
        fields = ('branch', 'index_tree', 'worktree_patch', 'untracked_tree', 'untracked',
                  'flags', 'stashes', 'config', 'identity')
        differing = [field for field in fields if getattr(after, field) != getattr(before, field)]
        if differing:
            raise FlurryError(f'{changed}: {", ".join(differing)} differ')

    @staticmethod
    def _unchanged_lock(prepared: Prepared) -> tuple[bytes, bytes, bytes | None]:
        """The lock's current state, which must be the one that was validated."""
        lock = prepared.trial / 'flake.lock'
        evidence = physical_file(lock)
        if prepared.lock_state is not None and evidence != prepared.lock_state:
            raise FlurryError(f'flake.lock changed after validation: {lock}')
        return evidence

    def _stash(self, repo: Path, marker: str) -> str:
        path = repo / marker
        if path.exists() or path.is_symlink() or self._answers(repo, 'ls-files', '--error-unmatch', '--', marker) or self._answers(repo, 'check-ignore', '--quiet', '--no-index', '--', marker):
            raise FlurryError(f'Recovery sentinel collision: {path} exists, is tracked or is ignored')
        path.write_bytes(self._marker_content(marker))
        self._git(repo, 'add', '--', marker, env={'GIT_LITERAL_PATHSPECS': '1'})
        self._git(repo, 'stash', 'push', '--include-untracked', '-m', f'flurry recovery {marker}')
        return self._text(repo, 'rev-parse', 'refs/stash')

    @staticmethod
    def _marker_content(marker: str) -> bytes:
        return f'flurry owned snapshot {marker}\n'.encode()

    def _remove_marker(self, repo: Path, marker: str) -> None:
        path = repo / marker
        content = self._marker_content(marker)
        if not path.is_file() or path.is_symlink() or path.read_bytes() != content or self._git(repo, 'show', f':{marker}') != content:
            raise FlurryError(f'Recovery sentinel changed; refusing removal: {path}')
        self._git(repo, 'rm', '-f', '--', marker)

    def _drop_stash(self, repo: Path, oid: str) -> None:
        for entry in self._text(repo, 'stash', 'list', '--format=%H %gd').splitlines():
            found, ref = entry.split(' ', 1)
            if found == oid:
                self._git(repo, 'stash', 'drop', ref)
                return

    def _check_collisions(self, repo: Path, objects: Path, before: str, after: str,
                          captured: set[str]) -> None:
        for name in self._paths(self._git(objects, 'diff', '--no-renames', '--name-only', '--diff-filter=ACRT', '-z', before, after)):
            if name in captured:
                continue
            candidate = Path(name)
            while str(candidate) != '.':
                path = repo / candidate
                # Absence is status 1 for an object and 128 for a path the tree lacks.
                absent = self.runner.git_status(objects, 'cat-file', '-e', f'{before}:{candidate}', allowed=(0, 1, 128)) != 0
                if absent and (path.exists() or path.is_symlink()):
                    if str(candidate) == name or not path.is_dir() or path.is_symlink():
                        raise FlurryError(f'Incoming path would overwrite untracked/ignored data: {path}')
                candidate = candidate.parent

    def _collisions(self, prepared: Prepared) -> None:
        captured = set()
        if prepared.dirty_mode == 'commit':
            captured.update(self._tree_paths(prepared.repo, prepared.original.index_tree))
            captured.update(prepared.original.untracked)
        self._check_collisions(prepared.repo, prepared.trial, prepared.original.head, prepared.head, captured)

    def _verify_stash(self, prepared: Prepared, stash: str) -> None:
        original = prepared.original
        if self._text(prepared.repo, 'rev-parse', f'{stash}^1') != original.head or self._text(prepared.repo, 'symbolic-ref', 'HEAD') != original.branch:
            raise FlurryError(f'Source HEAD/branch changed during capture in {prepared.repo}; the actual state is retained in recovery stash {stash}')
        with tempfile.TemporaryDirectory(prefix='flurry-stash-check-', dir=prepared.trial.parent) as temporary:
            env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index'), 'GIT_LITERAL_PATHSPECS': '1'}
            self._git(prepared.repo, 'read-tree', original.index_tree, env=env)
            if original.worktree_patch:
                self._git(prepared.repo, 'apply', '--cached', '--binary', input_data=original.worktree_patch, env=env)
            expected_worktree = self._text(prepared.repo, 'write-tree', env=env)
            for tree, expected in ((f'{stash}^2', original.index_tree), (stash, expected_worktree)):
                self._git(prepared.repo, 'read-tree', tree, env=env)
                self._git(prepared.repo, 'update-index', '--force-remove', '--', prepared.marker, env=env)
                if self._text(prepared.repo, 'write-tree', env=env) != expected:
                    raise FlurryError(f'Source changed during capture in {prepared.repo}: tracked content of recovery stash {stash} ({tree}) '
                                      'is not the rehearsed state; the actual state is retained in that stash')
            if self._text(prepared.repo, 'rev-parse', f'{stash}^3^{{tree}}') != original.untracked_tree:
                raise FlurryError(f'Source changed during capture in {prepared.repo}: untracked files of recovery stash {stash} '
                                  'are not the rehearsed ones; the actual state is retained in that stash')

    def _is_ancestor(self, repo: Path, baseline: str, head: str) -> bool:
        with error_context('Could not verify rebase ancestry; originals unchanged'):
            return self._answers(repo, 'merge-base', '--is-ancestor', baseline, head)

    def _clean_candidates(self, repo: Path, witness: CleanCheckout, destination: Path, fetched: str) -> tuple[CleanCheckout, CleanCheckout] | None:
        context = Context.inspect(destination, self.runner)
        if context is None or not context.valid(self.runner) or context.merge_attributes != witness.context.merge_attributes:
            return None
        if fetched != witness.head:
            if not self._is_ancestor(destination, fetched, witness.head):
                return None
            baseline = Manifest.load(destination, self.runner, fetched)
            if baseline is None:
                return None
            extra = set(baseline.attributes).difference(witness.manifest.attributes)
            if extra:
                def guarded(ctx):
                    return replace(ctx, attrs=ctx.attrs + tuple(ctx.repo / name for name in extra))
                witness = replace(witness, context=guarded(witness.context))
                context = guarded(context)
            # No Git command reads source files through attributes before verify() reads them all again.
            if not witness.matches(repo, self.runner, known_contents=True):
                return None
            if (reason := context.invalid(self.runner)) is not None:
                raise FlurryError(f'Git attribute or configuration context changed in the rehearsal {destination}: {reason}')
        if os.path.lexists(destination / '.git/index') or any(os.path.lexists(destination / path) for path in witness.manifest.attributes):
            return None
        return witness, replace(witness, context=context, stashes=b'')

    def prepare(self, repo: Path, destination: Path, baseline: str, dirty_mode: str,
                message: str | None, commit_scope: str | None, *, remote: str = 'origin',
                witness: CleanCheckout | None = None, remote_url: str | None = None) -> Prepared:
        repo, destination = repo.resolve(), destination.absolute()
        if witness is not None and witness.context.repo != repo:
            raise FlurryError(f'Clean witness of {witness.context.repo} does not belong to this checkout: {repo}')
        if destination.exists():
            raise FlurryError(f'Trial destination must not exist: {destination}')
        if destination == repo or repo in destination.parents:
            raise FlurryError(f'Trial destination {destination} must be outside the source worktree {repo}')
        if dirty_mode not in ('reject', 'preserve', 'commit'):
            raise FlurryError(f'Unknown dirty mode: {dirty_mode!r}')
        if dirty_mode == 'commit' and (not message or commit_scope not in ('staged', 'all')):
            raise FlurryError(f'Dirty commit requires a message and explicit staged/all scope, got scope {commit_scope!r}')
        if dirty_mode != 'commit' and (message is not None or commit_scope is not None):
            raise FlurryError(f'Commit message/scope only apply to dirty commit mode, not to {dirty_mode!r}')
        marker = f'.flurry-{uuid.uuid4().hex}'
        url = remote_url if witness is not None and remote_url is not None else self._text(repo, 'remote', 'get-url', remote)
        if remote_url is not None and url != remote_url:
            raise FlurryError(f'URL of remote {remote} changed during rehearsal in {repo}: planned {shown_url(remote_url)}, now {shown_url(url)}')
        if not url or url.startswith('-') or url.startswith('ext::'):
            raise FlurryError(f'Unsupported or empty URL {shown_url(url)!r} for remote {remote} in {repo}')
        ref = baseline if baseline.startswith('refs/heads/') else f'refs/heads/{baseline}'
        self.runner.check_branch(repo, ref)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fetched = None
        if witness is not None:
            self._clone(repo, destination, witness.context.identity, url)
            self._git(destination, 'fetch', '--no-recurse-submodules', 'origin', f'+{ref}:refs/flurry/baseline')
            observed = os.fsdecode(self._git(destination, 'rev-parse', 'refs/flurry/baseline', 'HEAD', 'HEAD^{tree}', *REFS)).removesuffix('\n').split('\n')
            fetched = observed[0]
            if tuple(observed[1:]) != (witness.head, witness.tree, witness.branch):
                raise FlurryError(f'Source changed during rehearsal: {repo}: HEAD, its tree or branch are now {", ".join(observed[1:])}; '
                                  f'planned {witness.head}, {witness.tree}, {witness.branch}')
            candidates = self._clean_candidates(repo, witness, destination, fetched)
            if candidates is not None:
                witness, trial = candidates
                self._git(destination, '--no-replace-objects', 'read-tree', '--reset', '-u', witness.tree)
                if os.path.lexists(destination / marker):
                    raise FlurryError(f'Recovery sentinel collision: {destination / marker} exists')
                if trial.context.may_ignore_marker(self.runner) and self._answers(destination, 'check-ignore', '--quiet', '--no-index', '--', marker):
                    raise FlurryError(f'Recovery sentinel collision: the ignore rules of {repo} hide {marker}')
                reason = trial.difference(destination, self.runner, known_refs=fetched == witness.head)
                if reason is not None:
                    raise FlurryError(f'Source content does not roundtrip losslessly in rehearsal {destination} of {repo}: {reason}')
                return Prepared(repo, destination, witness, witness.head, fetched, witness.branch,
                                remote, url, '', marker, dirty_mode, clean_trial=trial)
        self._preflight_source(repo, marker, witness)
        original = self._checked_capture(repo, destination.parent, witness)
        dirty = bool(self._git(repo, 'status', '--porcelain', '--untracked-files=all'))
        if dirty_mode == 'reject' and dirty:
            raise FlurryError(f'Dirty source rejected: {repo}; choose --preserve or an explicit --commit scope')
        if fetched is None:
            self._clone(repo, destination, original.identity, url)
        self._git(destination, 'read-tree', original.index_tree)
        if self._attributes_file(repo) != self._attributes_file(destination):
            raise FlurryError(f'Source and rehearsal use different global Git attribute files: {self._attributes_file(repo)} in {repo}, '
                              f'{self._attributes_file(destination)} in {destination}')
        paths = tuple(sorted({item.path for item in original.files} | {marker, 'flake.lock'}))
        self._filter_views(destination, paths)
        self._git(destination, 'checkout-index', '--all', '--force')
        if original.worktree_patch:
            self._git(destination, 'apply', '--binary', input_data=original.worktree_patch)
        if original.untracked:
            with tempfile.TemporaryDirectory(prefix='flurry-checkout-', dir=destination.parent) as temporary:
                env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
                self._git(destination, 'read-tree', original.untracked_tree, env=env)
                self._reject_filters(destination, original.untracked, (), env, 'untracked restoration')
                self._git(destination, 'checkout-index', '--all', env=env)
        self._filter_views(destination, paths)
        restored = self._files(destination, tuple(item.path for item in original.files))
        if restored != original.files:
            raise FlurryError(f'Source content does not roundtrip losslessly in rehearsal {destination} of {repo}: '
                              f'files differ: {changed_files(original.files, restored)}')
        prepared = Prepared(repo, destination, original, original.head, '', original.branch,
                            remote, url, '', marker, dirty_mode, source_witness=witness)
        if dirty_mode == 'commit' and dirty:
            if commit_scope == 'all':
                self._git(destination, 'add', '--all')
            if self._text(destination, 'write-tree') != self._text(destination, 'rev-parse', 'HEAD^{tree}'):
                self._commit(prepared, message)
        remaining_paths = set(self._paths(self._git(destination, 'diff', '--cached', 'HEAD', '--name-only', '-z')))
        remaining_paths.update(self._paths(self._git(destination, 'diff', '--name-only', '-z')))
        remaining_paths.update(self._paths(self._git(destination, 'ls-files', '--others', '--exclude-standard', '-z')))
        overlap = remaining_paths.intersection({'flake.nix', 'flake.lock'})
        if overlap:
            raise FlurryError(f'Preserved user flake.nix/flake.lock edits overlap lock generation in {repo}: {listed(overlap)}; commit or reconcile them first')
        prepared.remaining_stash = self._stash(destination, marker)
        if fetched is None:
            self._git(destination, 'fetch', '--no-recurse-submodules', 'origin', f'+{ref}:refs/flurry/baseline')
            fetched = self._text(destination, 'rev-parse', 'refs/flurry/baseline')
        prepared.baseline = fetched
        if any(Path(path).name == '.gitattributes' for path in remaining_paths):
            incoming = [path for path in self._paths(self._git(destination, 'diff', '--name-only', '-z', original.head, prepared.baseline))
                        if Path(path).name == '.gitattributes']
            if incoming:
                preserved = [path for path in remaining_paths if Path(path).name == '.gitattributes']
                raise FlurryError(f'Cannot safely merge preserved .gitattributes edits ({listed(preserved)}) with incoming attribute changes '
                                  f'({listed(incoming)}) in {repo}; commit or reconcile the local attribute edits first')
        self._tree_filters(prepared, prepared.baseline)
        if not self._is_ancestor(destination, prepared.baseline, 'HEAD'):
            try:
                self._git(destination, '-c', 'core.editor=true', 'rebase', '--no-autostash', '--no-update-refs', 'refs/flurry/baseline',
                          env={'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'})
            except FlurryError as error:
                raise FlurryError(f'Rebase rehearsal failed; originals unchanged: {repo} does not rebase onto {remote}/{ref.removeprefix("refs/heads/")} '
                                  f'({fetched}). Rebase it yourself, or inspect the retained trial {destination}: {error}') from error
        prepared.head = self._text(destination, 'rev-parse', 'HEAD')
        self._no_gitlinks(destination, prepared.head)
        self.rehearse_restore(prepared)
        return prepared

    def _clone(self, repo: Path, destination: Path, identity: tuple[tuple[str, str], ...], url: str) -> None:
        config = [arg for key, value in dict(identity).items() for arg in ('--config', f'{key}={value}')]
        # A path source is cloned by linking its immutable object files, or by copying them across filesystems.
        self.runner.run(['git', '-c', 'core.fsmonitor=false', 'clone', '--quiet', '--no-checkout',
                         '--config', 'core.fsmonitor=false', '--config', f'checkout.workers={CHECKOUT_WORKERS}',
                         *config, '--', str(repo), str(destination)], None)
        self._git(destination, 'remote', 'set-url', 'origin', url)

    def verify(self, prepared: Prepared) -> None:
        original = prepared.original
        self._preflight_source(prepared.repo, prepared.marker, original if isinstance(original, CleanCheckout) else prepared.source_witness)
        if isinstance(original, Snapshot):
            observed = self._capture(prepared.repo, prepared.trial.parent)
            if observed != original:
                raise FlurryError(f'Source changed during rehearsal: {prepared.repo}: {original.differences(observed)}')
            url = self._text(prepared.repo, 'remote', 'get-url', prepared.remote)
            if url != prepared.remote_url:
                raise FlurryError(f'Source changed during rehearsal: {prepared.repo}: URL of remote {prepared.remote} is now {shown_url(url)}, '
                                  f'planned {shown_url(prepared.remote_url)}')

    def requires_promotion(self, prepared: Prepared) -> bool:
        if prepared.clean_trial is not None:
            return False
        if (prepared.head != prepared.original.head or prepared.restored is None
                or not prepared.restored.same_checkout(prepared.original)):
            return True
        restored = self.rehearse_restore(prepared, checkpoint_trial=True)
        if not restored.same_checkout(prepared.original):
            raise FlurryError(f'Final restore rehearsal in {prepared.trial} no longer matches the original checkout {prepared.repo}: '
                              + prepared.original.differences(restored, checkout_only=True))
        return False

    def rehearse_restore(self, prepared: Prepared, *, checkpoint_trial: bool = False) -> Snapshot:
        self._tree_filters(prepared, prepared.head)
        head = self._text(prepared.trial, 'rev-parse', 'HEAD')
        # Git's untracked cache can still report directories emptied by rehearsal cleanup.
        dirt = self._text(prepared.trial, '--no-optional-locks', '-c', 'core.untrackedCache=false',
                          'status', '--porcelain', '--untracked-files=normal')
        if head != prepared.head or dirt:
            found = f'HEAD is {head}, prepared {prepared.head}' if head != prepared.head else 'changes: ' + ', '.join(dirt.splitlines())
            raise FlurryError(f'Restore rehearsal requires a clean trial at the prepared commit: {prepared.trial} ({found})')
        self._collisions(prepared)
        try:
            self._git(prepared.trial, 'stash', 'apply', '--index', prepared.remaining_stash)
            self._remove_marker(prepared.trial, prepared.marker)
        except FlurryError as error:
            raise FlurryError(f'Dirty restore rehearsal failed; originals unchanged. The preserved edits of {prepared.repo} do not apply '
                              f'to the prepared commit {prepared.head}; inspect the retained trial {prepared.trial}: {error}') from error
        prepared.restored = self._capture(prepared.trial, prepared.trial.parent)
        # Destructive writes below are confined to our disposable trial and captured paths.
        self._git(prepared.trial, 'reset', '--hard', '--no-recurse-submodules', prepared.head)
        self._remove_untracked(prepared.trial, prepared.restored.untracked)
        if checkpoint_trial:
            prepared.pristine = self._capture(prepared.trial, prepared.trial.parent)
        return prepared.restored

    def _remove_untracked(self, repo: Path, paths: tuple[str, ...]) -> None:
        for name in paths:
            path = repo / name
            for parent in path.parents:
                if parent == repo:
                    break
                if parent.is_symlink():
                    raise FlurryError(f'Refusing untracked removal through a symlink: {path} (symlink: {parent})')
            if path.is_file() or path.is_symlink():
                path.unlink()
            elif path.exists():
                raise FlurryError(f'Refusing to remove non-file recovery path: {path}')

    def verify_trial(self, prepared: Prepared) -> None:
        if prepared.clean_trial is not None:
            reason = prepared.clean_trial.difference(prepared.trial, self.runner)
        else:
            self._preflight(prepared.trial, (prepared.marker,))
            observed = self._capture(prepared.trial, prepared.trial.parent)
            if prepared.pristine is None:
                reason = 'no final restore rehearsal was recorded'
            else:
                reason = None if observed == prepared.pristine else prepared.pristine.differences(observed)
        if reason is not None:
            raise FlurryError(f'Final restore rehearsal no longer matches the prepared trial: {prepared.trial}: {reason}')

    def expose_new_lock(self, prepared: Prepared) -> None:
        # Nix's Git fetcher cannot see a new, untracked flake.lock during validation.
        self._git(prepared.trial, 'add', '--intent-to-add', '--', 'flake.lock')

    def commit_lock(self, prepared: Prepared, message: str = 'Update flake.lock') -> None:
        trial = prepared.clean_trial
        lock = prepared.trial / 'flake.lock'
        evidence = self._unchanged_lock(prepared)
        if trial is not None:
            mode, digest, _ = evidence
            old_mode = trial.manifest.entries.get('flake.lock', (b'missing', b''))[0]
            if mode == old_mode and digest == trial.physical.get('flake.lock', b''):
                return
            reason = ('flake.lock is not a regular file' if lock.is_symlink() or not lock.is_file()
                      else trial.difference(prepared.trial, self.runner, except_lock=True))
            if reason is not None:
                raise FlurryError(f'Lock generation changed the trial outside flake.lock: {prepared.trial}: {reason}')
            # Before the capture below runs attribute-aware Git commands in the source.
            self.verify(prepared)
            prepared.source_witness = prepared.original
            prepared.original = self._checked_capture(prepared.repo, prepared.trial.parent, prepared.source_witness)
            prepared.clean_trial = None
        head = self._text(prepared.trial, 'rev-parse', 'HEAD')
        if head != prepared.head:
            raise FlurryError(f'Trial HEAD changed before lock commit: {prepared.trial} is at {head}, prepared {prepared.head}')
        changed = set(self._paths(self._git(prepared.trial, 'diff', 'HEAD', '--name-only', '-z')))
        changed.update(self._paths(self._git(prepared.trial, 'ls-files', '--others', '--exclude-standard', '-z')))
        if changed - {'flake.lock'}:
            raise FlurryError(f'Lock generation changed paths other than flake.lock in {prepared.trial}: {listed(changed - {"flake.lock"})}')
        if changed:
            self._git(prepared.trial, 'add', '--', 'flake.lock')
            self._commit(prepared, message, lock_only=True)
            prepared.head = self._text(prepared.trial, 'rev-parse', 'HEAD')
            prepared.restored = None
        if trial is not None:
            prepared.remaining_stash = self._stash(prepared.trial, prepared.marker)

    def promote(self, prepared: Prepared, run_id: str, *, before_source_write: Callable[[], None] | None = None) -> Recovery:
        if re.fullmatch(r'[A-Za-z0-9_-]+', run_id) is None:
            raise FlurryError(f'Invalid recovery run identifier: {run_id!r}')
        self.verify(prepared)
        self.rehearse_restore(prepared, checkpoint_trial=True)
        suffix = hashlib.sha256(str(prepared.repo).encode()).hexdigest()[:16]
        prefix = f'refs/flurry/{run_id}/{suffix}'
        record = Recovery(prepared, f'{prefix}/stash', f'{prefix}/remaining', f'{prefix}/prepared', '', None, 'untouched')
        if before_source_write is not None:
            before_source_write()
        for ref in (record.stash_ref, record.remaining_ref, record.prepared_ref):
            if self._answers(prepared.repo, 'show-ref', '--verify', '--quiet', ref):
                raise FlurryError(f'Recovery ref already exists: {ref} in {prepared.repo}')
        self._git(prepared.repo, 'fetch', '--no-tags', '--no-recurse-submodules', str(prepared.trial),
                  f'{prepared.remaining_stash}:{record.remaining_ref}', f'{prepared.head}:{record.prepared_ref}')
        self.verify(prepared)
        try:
            record.phase = 'stashing'
            record.original_stash = self._stash(prepared.repo, prepared.marker)
            self._git(prepared.repo, 'update-ref', record.stash_ref, record.original_stash)
            record.phase = 'captured'
            self._verify_stash(prepared, record.original_stash)
            # Checkout is restricted to the verified source, captured by the owned recovery stash.
            self._git(prepared.repo, 'checkout', '--no-recurse-submodules', '--no-overwrite-ignore', '-B', prepared.branch.removeprefix('refs/heads/'), prepared.head)
            record.phase = 'checked-out'
            restore = record.original_stash if prepared.dirty_mode != 'commit' else record.remaining_ref
            self._git(prepared.repo, 'stash', 'apply', '--index', restore)
            self._remove_marker(prepared.repo, prepared.marker)
            self._drop_stash(prepared.repo, record.original_stash)
            observed = self._capture(prepared.repo, prepared.trial.parent)
            expected = prepared.restored
            if expected is None:
                raise FlurryError(f'No restore rehearsal recorded what {prepared.repo} must look like after promotion')
            original = prepared.original
            if not observed.same_checkout(expected) or observed.stashes != original.stashes or observed.config != original.config or observed.identity != original.identity:
                found = '; '.join(part for part in (
                    '' if observed.same_checkout(expected) else expected.differences(observed, checkout_only=True),
                    'stash entries differ' if observed.stashes != original.stashes else '',
                    'Git configuration differs' if observed.config != original.config else '',
                    'author/committer identity differs' if observed.identity != original.identity else '',
                ) if part)
                raise FlurryError(f'Promotion postcondition changed: the checkout is not the rehearsed result ({found}); refusing ownership of unexpected edits')
            record.promoted = observed
            record.phase = 'promoted'
            return record
        except FlurryError as error:
            raise PromotionError(f'Promotion of {prepared.repo} failed in phase {record.phase!r}; recovery artifacts retained under {prefix} '
                                 f'and in the trial {prepared.trial}: {error}', record) from error

    def verify_promoted(self, record: Recovery) -> None:
        item = record.prepared
        self._preflight(item.repo, (item.marker,))
        observed = self._capture(item.repo, item.trial.parent)
        if record.promoted is None or observed != record.promoted:
            found = 'the promotion did not complete' if record.promoted is None else record.promoted.differences(observed)
            raise FlurryError(f'Source changed after promotion: {item.repo}: {found}')

    def cleanup(self, record: Recovery) -> None:
        if record.phase != 'promoted':
            raise FlurryError(f'Refusing cleanup of incomplete promotion recovery data in {record.prepared.repo} (phase {record.phase!r}, refs {record.stash_ref.rpartition("/")[0]}/)')
        refs = (
            (record.stash_ref, record.original_stash),
            (record.remaining_ref, record.prepared.remaining_stash),
            (record.prepared_ref, record.prepared.head),
        )
        # Compare-and-delete all owned refs atomically; never follow symbolic refs.
        commands = 'start\n' + ''.join(f'delete {ref} {oid}\n' for ref, oid in refs) + 'prepare\ncommit\n'
        self._git(record.prepared.repo, 'update-ref', '--no-deref', '--stdin', input_data=commands.encode())
        record.phase = 'cleaned'

    def recover(self, record: Recovery) -> None:
        prepared = record.prepared
        repo = prepared.repo
        # An incomplete checkout/restore may contain uncaptured concurrent edits: never guess.
        if record.phase != 'promoted' or record.promoted is None:
            raise FlurryError(f'Ambiguous incomplete promotion of {repo} (phase {record.phase!r}); manual recovery required using {record.stash_ref}')
        self._preflight(repo, (prepared.marker,))
        self._tree_filters(prepared, prepared.original.head)
        observed = self._capture(repo, prepared.trial.parent)
        if observed != record.promoted:
            raise FlurryError(f'Source changed since promotion; refusing destructive recovery: {repo}: {record.promoted.differences(observed)}')
        if self._text(repo, 'show', f'{record.stash_ref}^2:{prepared.marker}') != self._marker_content(prepared.marker).decode().strip():
            raise FlurryError(f'Recovery stash {record.stash_ref} in {repo} does not carry the sentinel {prepared.marker} of this run')
        self._check_collisions(repo, repo, record.promoted.head, prepared.original.head, set())
        # Only our exact promoted state may be reset; never clean or recurse into children.
        self._git(repo, 'reset', '--hard', '--no-recurse-submodules', prepared.original.head)
        self._remove_untracked(repo, record.promoted.untracked)
        self._git(repo, 'stash', 'apply', '--index', record.stash_ref)
        self._remove_marker(repo, prepared.marker)
        recovered = self._capture(repo, prepared.trial.parent)
        if recovered != prepared.original:
            raise FlurryError(f'Recovery postcondition failed in {repo} ({prepared.original.differences(recovered)}); retain {record.stash_ref}')
        record.phase = 'recovered'

    def push(self, repo: Path, remote: str, destination_ref: str, expected_oid: str, *, push_url: str, verify_source: Callable[[], None] | None = None) -> None:
        self.runner.check_branch(repo, destination_ref)
        if verify_source is not None:
            verify_source()
        if re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', expected_oid) is None:
            raise FlurryError(f'Refusing to push {expected_oid!r} from {repo}: not a full commit ID')
        if verify_source is None:
            head = self._text(repo, 'rev-parse', 'HEAD')
            if head != expected_oid:
                raise FlurryError(f'HEAD changed before push: {repo} is at {head}, prepared {expected_oid}')
        # Ordinary source push hooks are honored; force and recursive submodule pushes are forbidden.
        self.runner.run(['git', '-C', str(repo), '-c', 'submodule.recurse=false', 'push',
                         '--recurse-submodules=no', '--', remote, f'{expected_oid}:{destination_ref}'], None)
        observed = remote_head(self.runner, repo, push_url, destination_ref)
        if observed != expected_oid:
            raise FlurryError(f'Remote verification failed after push from {repo}: {destination_ref} at {shown_url(push_url)} is '
                              f'{observed or "absent"}, pushed {expected_oid}')
