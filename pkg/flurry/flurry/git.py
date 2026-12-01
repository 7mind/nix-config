from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import re
import shlex
import stat
import tempfile
import uuid
from typing import Callable

from .clean import REFS, CleanCheckout, Context, Manifest, checkout_head, physical_file, unscoped
from .process import FlurryError, Runner, remote_head


@dataclass(frozen=True)
class FileState:
    path: str
    kind: str
    executable: bool
    digest: str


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
        for variable in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR',
                         'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
                         'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS', 'GIT_NAMESPACE'):
            if runner.environment.get(variable):
                raise FlurryError(f'Ambient Git routing/configuration is unsupported: {variable}')
        self.runner = runner

    def _git(self, repo: Path, *args: str, input_data: bytes | None = None,
             env: dict[str, str] | None = None, check: bool = True) -> bytes:
        return self.runner.call([
            'git', '-C', str(repo), '-c', 'submodule.recurse=false',
            '-c', 'diff.ignoreSubmodules=all', '-c', 'core.hooksPath=/dev/null',
            *args,
        ], None, input_data, {} if env is None else env, check).stdout

    def _text(self, repo: Path, *args: str, **kwargs) -> str:
        return self._git(repo, *args, **kwargs).decode(errors='surrogateescape').strip()

    def _succeeds(self, repo: Path, *args: str) -> bool:
        result = self.runner.call([
            'git', '-C', str(repo), '-c', 'submodule.recurse=false',
            '-c', 'core.hooksPath=/dev/null', *args,
        ], None, None, {}, False)
        return result.returncode == 0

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
        for name in sorted(set(paths)):
            path = repo / name
            if path.is_symlink():
                result.append(FileState(name, 'symlink', False,
                                        hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()))
            elif not path.exists():
                result.append(FileState(name, 'missing', False, ''))
            elif path.is_file():
                result.append(FileState(name, 'file', bool(path.stat().st_mode & stat.S_IXUSR),
                                        hashlib.sha256(path.read_bytes()).hexdigest()))
            else:
                raise FlurryError(f'Unsupported directory/file or tracked path obstruction: {path}')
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
                raise FlurryError(f'Cannot resolve {kind} identity in {repo}')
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
                    raise FlurryError(f'Unsupported untracked directory/file in {repo}: {name}')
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
        if witness is None:
            self._preflight(repo, (marker,))
        elif not witness.matches(repo, self.runner):
            raise FlurryError(f'Source changed during rehearsal: {repo}')

    def _checked_capture(self, repo: Path, scratch: Path, witness: CleanCheckout | None) -> Snapshot:
        snapshot = self._capture(repo, scratch)
        if witness is not None:
            files = tuple(FileState(name, 'symlink' if mode == b'120000' else 'file', mode == b'100755', witness.physical[name].hex())
                          for name, (mode, _) in sorted(witness.manifest.entries.items()))
            flags = b''.join(b'H ' + name + b'\0' for name in sorted(map(os.fsencode, witness.manifest.entries)))
            overrides = b'submodule.recurse\nfalse\0diff.ignoresubmodules\nall\0core.hookspath\n/dev/null\0'
            if (snapshot.head != witness.head or snapshot.branch != witness.branch or snapshot.index_tree != witness.tree
                    or snapshot.untracked or snapshot.worktree_patch or snapshot.stashes != witness.stashes or snapshot.files != files or snapshot.flags != flags
                    or snapshot.config != unscoped(witness.context.config) + overrides or dict(snapshot.identity) != dict(witness.context.identity)
                    or not witness.matches(repo, self.runner)):
                raise FlurryError(f'Source changed during rehearsal: {repo}')
        return snapshot

    def _no_gitlinks(self, repo: Path, tree: str) -> None:
        if any(item.startswith(b'160000 ') for item in self._git(repo, 'ls-tree', '-r', '-z', tree).split(b'\0')):
            raise FlurryError(f'Gitlink-bearing parent repositories are unsupported: {repo}')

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
        attributes = {str(parent / '.gitattributes') for path in paths for parent in Path(path).parents}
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
        if not self._succeeds(repo, 'symbolic-ref', '--quiet', 'HEAD'):
            raise FlurryError(f'Detached HEAD in {repo}')
        gitdir = Path(self._text(repo, 'rev-parse', '--absolute-git-dir'))
        for name in ('rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'sequencer', 'BISECT_LOG', 'index.lock'):
            if (gitdir / name).exists():
                raise FlurryError(f'Existing Git operation ({name}) in {repo}')
        if self._git(repo, 'ls-files', '--unmerged'):
            raise FlurryError(f'Unmerged index in {repo}')
        if self._text(repo, 'config', '--bool', 'core.sparseCheckout', check=False) == 'true':
            raise FlurryError(f'Sparse checkout is unsupported: {repo}')
        for entry in self._git(repo, 'ls-files', '-v', '-z').split(b'\0'):
            if entry and (chr(entry[0]).islower() or entry.startswith(b'S')):
                raise FlurryError(f'Special index flags in {repo}; clear assume-unchanged/skip-worktree')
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
        for modes in (head_modes, index_modes):
            if b'160000' in modes.values():
                raise FlurryError(f'Gitlink-bearing parent repositories are unsupported: {repo}')
            for name in modes:
                path = repo / name
                if path.is_dir() and not path.is_symlink():
                    raise FlurryError(f'Directory obstructs original tracked path: {path}')
                for parent in path.parents:
                    if parent == repo:
                        break
                    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                        raise FlurryError(f'Physical path obstructs original tracked tree: {parent}')
        for name in self._paths(self._git(repo, 'diff', '--cached', '--no-renames', '--name-only', '--diff-filter=D', '-z', 'HEAD')):
            path = repo / name
            if (path.exists() or path.is_symlink()) and self._succeeds(repo, 'check-ignore', '--quiet', '--no-index', '--', name):
                raise FlurryError(f'Ignored replacement of staged-deleted path: {path}')
        paths = tuple(sorted(head_modes.keys() | index_modes.keys()
                             | set(self._paths(self._git(repo, 'ls-files', '--others', '--exclude-standard', '-z')))
                             | set(extra_paths) | {'flake.lock'}))
        self._uncaptured_attributes(repo, paths, set(paths))
        self._filter_views(repo, paths)
        if self._text(repo, 'config', 'core.autocrlf', check=False) not in ('', 'false'):
            raise FlurryError(f'Git EOL conversion may be lossy; core.autocrlf is unsupported: {repo}')
        attributes = Path(self._text(repo, 'rev-parse', '--git-path', 'info/attributes'))
        if not attributes.is_absolute():
            attributes = repo / attributes
        if attributes.exists() and attributes.read_bytes().strip():
            raise FlurryError(f'Source-only info/attributes are unsupported: {repo}')

    def _commit(self, prepared: Prepared, message: str, *, lock_only: bool = False) -> None:
        hooks = self.runner.git_path(prepared.repo, '--git-path', 'hooks')
        before = self._capture(prepared.trial, prepared.trial.parent)
        if lock_only:
            delta = self._paths(self._git(prepared.trial, 'diff-tree', '--no-renames', '--name-only', '-r', '-z', prepared.head, before.index_tree))
            if delta != ('flake.lock',) or before.worktree_patch or before.untracked or before.head != prepared.head:
                raise FlurryError('Lock commit would change paths other than the validated flake.lock')
            if prepared.lock_state is not None and physical_file(prepared.trial / 'flake.lock') != prepared.lock_state:
                raise FlurryError('flake.lock changed after validation')
        self._git(prepared.trial, '-c', f'core.hooksPath={hooks}', 'commit', '-m', message,
                  env={'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'})
        changed = f'Commit hooks changed the prepared candidate; inspect retained trial: {prepared.trial}'
        parents = self._text(prepared.trial, 'rev-list', '--parents', '--max-count=1', 'HEAD').split()
        if len(parents) != 2 or parents[1] != before.head or self._text(prepared.trial, 'rev-parse', 'HEAD^{tree}') != before.index_tree:
            raise FlurryError(changed)
        # Check raw contents/configuration before snapshotting can invoke attribute machinery.
        untracked = self._paths(self._git(prepared.trial, 'ls-files', '--others', '--exclude-standard', '-z'))
        paths = tuple(item.path for item in before.files) + untracked
        if (self._text(prepared.trial, 'write-tree') != before.index_tree
                or self._git(prepared.trial, 'config', '--null', '--list') != before.config
                or self._files(prepared.trial, paths) != before.files):
            raise FlurryError(changed)
        after = self._capture(prepared.trial, prepared.trial.parent)
        # Raw files above retain deleted HEAD paths that the new snapshot no longer lists.
        fields = ('branch', 'index_tree', 'worktree_patch', 'untracked_tree', 'untracked',
                  'flags', 'stashes', 'config', 'identity')
        if any(getattr(after, field) != getattr(before, field) for field in fields):
            raise FlurryError(changed)

    def _stash(self, repo: Path, marker: str) -> str:
        path = repo / marker
        if path.exists() or path.is_symlink() or self._succeeds(repo, 'ls-files', '--error-unmatch', '--', marker) or self._succeeds(repo, 'check-ignore', '--quiet', '--no-index', '--', marker):
            raise FlurryError(f'Recovery sentinel collision: {path}')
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
                if not self._succeeds(objects, 'cat-file', '-e', f'{before}:{candidate}') and (path.exists() or path.is_symlink()):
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
            raise FlurryError('Source HEAD/branch changed during capture; actual recovery stash retained')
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
                    raise FlurryError('Source changed during capture; actual captured stash retained')
            if self._text(prepared.repo, 'rev-parse', f'{stash}^3^{{tree}}') != original.untracked_tree:
                raise FlurryError('Source changed during capture; actual captured untracked stash retained')

    def _is_ancestor(self, repo: Path, baseline: str, head: str) -> bool:
        result = self.runner.call(['git', '-C', str(repo), '-c', 'submodule.recurse=false', '-c', 'core.hooksPath=/dev/null',
                                   'merge-base', '--is-ancestor', baseline, head], None, None, {}, False)
        if result.returncode not in (0, 1):
            raise FlurryError('Could not verify rebase ancestry; originals unchanged')
        return result.returncode == 0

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
            if not witness.matches(repo, self.runner):
                return None
            if not context.valid(self.runner):
                raise FlurryError(f'Git attribute or configuration context changed in the rehearsal: {destination}')
        if os.path.lexists(destination / '.git/index') or any(os.path.lexists(destination / path) for path in witness.manifest.attributes):
            return None
        return witness, replace(witness, context=context, stashes=b'')

    def prepare(self, repo: Path, destination: Path, baseline: str, dirty_mode: str,
                message: str | None, commit_scope: str | None, *, remote: str = 'origin',
                witness: CleanCheckout | None = None, remote_url: str | None = None) -> Prepared:
        repo, destination = repo.resolve(), destination.absolute()
        if witness is not None and witness.context.repo != repo:
            raise FlurryError(f'Clean witness does not belong to this checkout: {repo}')
        if destination.exists():
            raise FlurryError(f'Trial destination must not exist: {destination}')
        if destination == repo or repo in destination.parents:
            raise FlurryError('Trial destination must be outside the source worktree')
        if dirty_mode not in ('reject', 'preserve', 'commit'):
            raise FlurryError(f'Unknown dirty mode: {dirty_mode}')
        if dirty_mode == 'commit' and (not message or commit_scope not in ('staged', 'all')):
            raise FlurryError('Dirty commit requires a message and explicit staged/all scope')
        if dirty_mode != 'commit' and (message is not None or commit_scope is not None):
            raise FlurryError('Commit message/scope only apply to dirty commit mode')
        marker = f'.flurry-{uuid.uuid4().hex}'
        url = remote_url if witness is not None and remote_url is not None else self._text(repo, 'remote', 'get-url', remote)
        if remote_url is not None and url != remote_url:
            raise FlurryError(f'Source remote URL changed during rehearsal: {repo}')
        if not url or url.startswith('-') or url.startswith('ext::'):
            raise FlurryError(f'Unsupported or empty remote URL in {repo}')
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
                raise FlurryError(f'Source changed during rehearsal: {repo}')
            candidates = self._clean_candidates(repo, witness, destination, fetched)
            if candidates is not None:
                witness, trial = candidates
                self._git(destination, '--no-replace-objects', 'read-tree', '--reset', '-u', witness.tree)
                if os.path.lexists(destination / marker):
                    raise FlurryError(f'Recovery sentinel collision: {destination / marker}')
                if trial.context.may_ignore_marker(self.runner):
                    ignored = self.runner.call(['git', '-C', str(destination), 'check-ignore', '--quiet', '--no-index', '--', marker], None, None, {}, False)
                    if ignored.returncode != 1:
                        raise FlurryError(f'Recovery sentinel collision or invalid ignore rules: {destination / marker}')
                if not trial.matches(destination, self.runner, known_refs=fetched == witness.head):
                    raise FlurryError(f'Source content does not roundtrip losslessly in rehearsal: {repo}')
                return Prepared(repo, destination, witness, witness.head, fetched, witness.branch,
                                remote, url, '', marker, dirty_mode, clean_trial=trial)
        self._preflight_source(repo, marker, witness)
        original = self._checked_capture(repo, destination.parent, witness)
        dirty = bool(self._git(repo, 'status', '--porcelain', '--untracked-files=all'))
        if dirty_mode == 'reject' and dirty:
            raise FlurryError(f'Dirty source rejected: {repo}')
        if fetched is None:
            self._clone(repo, destination, original.identity, url)
        self._git(destination, 'read-tree', original.index_tree)
        if self._attributes_file(repo) != self._attributes_file(destination):
            raise FlurryError(f'Source and rehearsal use different global Git attribute files: {repo}')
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
        if self._files(destination, tuple(item.path for item in original.files)) != original.files:
            raise FlurryError(f'Source content does not roundtrip losslessly in rehearsal: {repo}')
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
        if remaining_paths.intersection({'flake.nix', 'flake.lock'}):
            raise FlurryError(f'Preserved user flake.nix/flake.lock edits overlap lock generation: {repo}')
        prepared.remaining_stash = self._stash(destination, marker)
        if fetched is None:
            self._git(destination, 'fetch', '--no-recurse-submodules', 'origin', f'+{ref}:refs/flurry/baseline')
            fetched = self._text(destination, 'rev-parse', 'refs/flurry/baseline')
        prepared.baseline = fetched
        if any(Path(path).name == '.gitattributes' for path in remaining_paths):
            incoming = self._paths(self._git(destination, 'diff', '--name-only', '-z', original.head, prepared.baseline))
            if any(Path(path).name == '.gitattributes' for path in incoming):
                raise FlurryError(f'Cannot safely merge preserved .gitattributes with incoming attribute changes: {repo}')
        self._tree_filters(prepared, prepared.baseline)
        if not self._is_ancestor(destination, prepared.baseline, 'HEAD'):
            try:
                self._git(destination, '-c', 'core.editor=true', 'rebase', '--no-autostash', '--no-update-refs', 'refs/flurry/baseline',
                          env={'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'})
            except FlurryError as error:
                raise FlurryError(f'Rebase rehearsal failed; originals unchanged: {error}') from error
        prepared.head = self._text(destination, 'rev-parse', 'HEAD')
        self._no_gitlinks(destination, prepared.head)
        self.rehearse_restore(prepared)
        return prepared

    def _clone(self, repo: Path, destination: Path, identity: tuple[tuple[str, str], ...], url: str) -> None:
        config = [arg for key, value in dict(identity).items() for arg in ('--config', f'{key}={value}')]
        self.runner.run(['git', '-c', 'core.fsmonitor=false', 'clone', '--quiet', '--local', '--no-hardlinks', '--no-checkout',
                         '--config', 'core.fsmonitor=false', *config, '--', str(repo), str(destination)], None)
        self._git(destination, 'remote', 'set-url', 'origin', url)

    def verify(self, prepared: Prepared) -> None:
        original = prepared.original
        self._preflight_source(prepared.repo, prepared.marker, original if isinstance(original, CleanCheckout) else prepared.source_witness)
        if isinstance(original, Snapshot) and (self._capture(prepared.repo, prepared.trial.parent) != original
                or self._text(prepared.repo, 'remote', 'get-url', prepared.remote) != prepared.remote_url):
            raise FlurryError(f'Source changed during rehearsal: {prepared.repo}')

    def requires_promotion(self, prepared: Prepared) -> bool:
        if prepared.clean_trial is not None:
            return False
        if (prepared.head != prepared.original.head or prepared.restored is None
                or not prepared.restored.same_checkout(prepared.original)):
            return True
        if not self.rehearse_restore(prepared, checkpoint_trial=True).same_checkout(prepared.original):
            raise FlurryError(f'Final restore rehearsal no longer matches the original checkout: {prepared.repo}')
        return False

    def rehearse_restore(self, prepared: Prepared, *, checkpoint_trial: bool = False) -> Snapshot:
        self._tree_filters(prepared, prepared.head)
        if self._text(prepared.trial, 'rev-parse', 'HEAD') != prepared.head or self._git(prepared.trial, 'status', '--porcelain'):
            raise FlurryError('Restore rehearsal requires a clean trial at the prepared commit')
        self._collisions(prepared)
        try:
            self._git(prepared.trial, 'stash', 'apply', '--index', prepared.remaining_stash)
            self._remove_marker(prepared.trial, prepared.marker)
        except FlurryError as error:
            raise FlurryError(f'Dirty restore rehearsal failed; originals unchanged: {error}') from error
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
                    raise FlurryError(f'Refusing untracked removal through a symlink: {path}')
            if path.is_file() or path.is_symlink():
                path.unlink()
            elif path.exists():
                raise FlurryError(f'Refusing to remove non-file recovery path: {path}')

    def verify_trial(self, prepared: Prepared) -> None:
        if prepared.clean_trial is not None:
            if not prepared.clean_trial.matches(prepared.trial, self.runner):
                raise FlurryError(f'Final restore rehearsal no longer matches the original checkout: {prepared.repo}')
        else:
            self._preflight(prepared.trial, (prepared.marker,))
            if prepared.pristine is None or self._capture(prepared.trial, prepared.trial.parent) != prepared.pristine:
                raise FlurryError(f'Final restore rehearsal no longer matches the prepared trial: {prepared.trial}')

    def expose_new_lock(self, prepared: Prepared) -> None:
        # Nix's Git fetcher cannot see a new, untracked flake.lock during validation.
        self._git(prepared.trial, 'add', '--intent-to-add', '--', 'flake.lock')

    def commit_lock(self, prepared: Prepared, message: str = 'Update flake.lock') -> None:
        trial = prepared.clean_trial
        lock = prepared.trial / 'flake.lock'
        evidence = physical_file(lock)
        if prepared.lock_state is not None and evidence != prepared.lock_state:
            raise FlurryError('flake.lock changed after validation')
        if trial is not None:
            mode, digest, _ = evidence
            old_mode = trial.manifest.entries.get('flake.lock', (b'missing', b''))[0]
            if mode == old_mode and digest == trial.physical.get('flake.lock', b''):
                return
            if lock.is_symlink() or not lock.is_file() or not trial.matches(prepared.trial, self.runner, except_lock=True):
                raise FlurryError(f'Lock generation changed the trial outside flake.lock: {prepared.trial}')
            self.verify(prepared)
            prepared.source_witness = prepared.original
            prepared.original = self._checked_capture(prepared.repo, prepared.trial.parent, prepared.source_witness)
            prepared.clean_trial = None
        if self._text(prepared.trial, 'rev-parse', 'HEAD') != prepared.head:
            raise FlurryError('Trial HEAD changed before lock commit')
        changed = set(self._paths(self._git(prepared.trial, 'diff', 'HEAD', '--name-only', '-z')))
        changed.update(self._paths(self._git(prepared.trial, 'ls-files', '--others', '--exclude-standard', '-z')))
        if changed - {'flake.lock'}:
            raise FlurryError('Lock generation changed paths other than flake.lock')
        if changed:
            self._git(prepared.trial, 'add', '--', 'flake.lock')
            self._commit(prepared, message, lock_only=True)
            prepared.head = self._text(prepared.trial, 'rev-parse', 'HEAD')
            prepared.restored = None
        if trial is not None:
            prepared.remaining_stash = self._stash(prepared.trial, prepared.marker)

    def promote(self, prepared: Prepared, run_id: str, *, before_source_write: Callable[[], None] | None = None) -> Recovery:
        if re.fullmatch(r'[A-Za-z0-9_-]+', run_id) is None:
            raise FlurryError('Invalid recovery run identifier')
        self.verify(prepared)
        self.rehearse_restore(prepared, checkpoint_trial=True)
        suffix = hashlib.sha256(str(prepared.repo).encode()).hexdigest()[:16]
        prefix = f'refs/flurry/{run_id}/{suffix}'
        record = Recovery(prepared, f'{prefix}/stash', f'{prefix}/remaining', f'{prefix}/prepared', '', None, 'untouched')
        if before_source_write is not None:
            before_source_write()
        for ref in (record.stash_ref, record.remaining_ref, record.prepared_ref):
            if self._succeeds(prepared.repo, 'show-ref', '--verify', '--quiet', ref):
                raise FlurryError(f'Recovery ref already exists: {ref}')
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
                raise FlurryError('Missing restore rehearsal postcondition')
            if not observed.same_checkout(expected) or observed.stashes != prepared.original.stashes or observed.config != prepared.original.config or observed.identity != prepared.original.identity:
                raise FlurryError('Promotion postcondition changed; refusing ownership of unexpected edits')
            record.promoted = observed
            record.phase = 'promoted'
            return record
        except FlurryError as error:
            raise PromotionError(f'Promotion failed; recovery artifacts retained under {prefix}: {error}', record) from error

    def verify_promoted(self, record: Recovery) -> None:
        item = record.prepared
        self._preflight(item.repo, (item.marker,))
        if record.promoted is None or self._capture(item.repo, item.trial.parent) != record.promoted:
            raise FlurryError(f'Source changed after promotion: {item.repo}')

    def cleanup(self, record: Recovery) -> None:
        if record.phase != 'promoted':
            raise FlurryError('Refusing cleanup of incomplete promotion recovery data')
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
            raise FlurryError(f'Ambiguous incomplete promotion; manual recovery required using {record.stash_ref}')
        self._preflight(repo, (prepared.marker,))
        self._tree_filters(prepared, prepared.original.head)
        if self._capture(repo, prepared.trial.parent) != record.promoted:
            raise FlurryError(f'Source changed since promotion; refusing destructive recovery: {repo}')
        if self._text(repo, 'show', f'{record.stash_ref}^2:{prepared.marker}') != self._marker_content(prepared.marker).decode().strip():
            raise FlurryError('Recovery stash sentinel does not match')
        self._check_collisions(repo, repo, record.promoted.head, prepared.original.head, set())
        # Only our exact promoted state may be reset; never clean or recurse into children.
        self._git(repo, 'reset', '--hard', '--no-recurse-submodules', prepared.original.head)
        self._remove_untracked(repo, record.promoted.untracked)
        self._git(repo, 'stash', 'apply', '--index', record.stash_ref)
        self._remove_marker(repo, prepared.marker)
        if self._capture(repo, prepared.trial.parent) != prepared.original:
            raise FlurryError(f'Recovery postcondition failed; retain {record.stash_ref}')
        record.phase = 'recovered'

    def push(self, repo: Path, remote: str, destination_ref: str, expected_oid: str, *, push_url: str, verify_source: Callable[[], None] | None = None) -> None:
        self.runner.check_branch(repo, destination_ref)
        if verify_source is not None:
            verify_source()
        if re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', expected_oid) is None or (verify_source is None and self._text(repo, 'rev-parse', 'HEAD') != expected_oid):
            raise FlurryError(f'HEAD changed before push: {repo}')
        # Ordinary source push hooks are honored; force and recursive submodule pushes are forbidden.
        self.runner.run(['git', '-C', str(repo), '-c', 'submodule.recurse=false', 'push',
                         '--recurse-submodules=no', '--', remote, f'{expected_oid}:{destination_ref}'], None)
        if remote_head(self.runner, repo, push_url, destination_ref) != expected_oid:
            raise FlurryError(f'Remote verification failed after push: {repo} {destination_ref}')
