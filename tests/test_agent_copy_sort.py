"""Tests for scripts/agent_copy_sort.py.

Every repository, remote, owner record and output folder lives in a
throwaway temp folder with its own HOME; the real home directory is never
scanned and nothing outside the temp folder is removed. Destructive paths
(worktree removal, clone-to-Trash via a stand-in Trash folder) run on Linux
and macOS alike.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT = Path(__file__).parents[1] / 'scripts/agent_copy_sort.py'
_spec = importlib.util.spec_from_file_location('agent_copy_sort', SCRIPT)
acs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acs)

GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')},
           'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}


def git(cwd, *args, check=True):
    return subprocess.run(['git', '-c', 'init.defaultBranch=main', '-c', 'protocol.file.allow=always', *args],  # ubs:ignore
                          cwd=cwd, env=GIT_ENV, check=check, capture_output=True, text=True)


def head(path):
    return git(path, 'rev-parse', 'HEAD').stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = base = Path(os.path.realpath(self.temp.name))
        self.home = base / 'home'
        self.tmproot = base / 'tmp'
        self.out = base / 'out'
        self.trash = base / 'trash'
        self.trash.mkdir()
        self.tmproot.mkdir(parents=True)
        self.remote = base / 'remote.git'
        git(base, 'init', '--bare', str(self.remote))
        self.repo = self.home / 'Desktop' / 'proj'
        self.repo.mkdir(parents=True)
        git(self.repo, 'init')
        (self.repo / 'a.txt').write_text('a')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'first')
        git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        git(self.repo, 'push', '-u', 'origin', 'main')
        git(self.repo, 'remote', 'set-head', 'origin', 'main')
        # The script strips GIT_* variables, so isolation comes from HOME.
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith('GIT_') and k not in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_STATE_HOME')}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / '.config'))
        safe = {**self.env, 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'}
        patcher = mock.patch.object(acs, 'SAFE_ENV', safe)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Linux hides some of this user's own programs (non-dumpable, e.g. CI runner
        # helpers). The tool refuses unless they are named; name only those that are
        # unreadable on this machine right now, never the test's own programs.
        ev = acs.process_evidence()
        self.accept = sorted({x.rsplit('(', 1)[0] for x in ev.unreadable})
        accept_patch = mock.patch.object(acs, 'ACCEPT_UNREADABLE', set(acs.DEFAULT_ACCEPT_UNREADABLE) | set(self.accept))
        accept_patch.start()
        self.addCleanup(accept_patch.stop)

    # ---------------------------------------------------------------- helpers
    def worktree(self, name, detach=None, age=True):
        path = self.repo / '.claude' / 'worktrees' / name
        if detach:
            git(self.repo, 'worktree', 'add', '--detach', str(path), detach)
        else:
            git(self.repo, 'worktree', 'add', '-b', name, str(path))
        if age:
            self.age(path)
        return path

    def age(self, path, days=10):
        stamp = time.time() - days * 86400
        gitdir = subprocess.run(['git', '-C', str(path), 'rev-parse', '--absolute-git-dir'],  # ubs:ignore -- argv list
                                capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()
        for p in [path, Path(gitdir) / 'index', Path(gitdir) / 'HEAD', Path(gitdir) / 'logs' / 'HEAD']:
            if p.exists():
                os.utime(p, (stamp, stamp))

    def commit(self, path, name='b.txt', text='b', msg='local'):
        (path / name).write_text(text)
        git(path, 'add', name)
        git(path, 'commit', '-m', msg)

    def owner(self, cwd, days_ago, archived=False, title='Test chat', sid='s1'):
        d = self.home / 'Library/Application Support/Claude/claude-code-sessions/a/b'
        d.mkdir(parents=True, exist_ok=True)
        rec = {'sessionId': sid, 'cwd': str(cwd), 'title': title, 'isArchived': archived,
               'lastActivityAt': int((time.time() - days_ago * 86400) * 1000)}
        (d / f'local_{sid}.json').write_text(json.dumps(rec))

    def clone(self, parent, name='proj', age=True):
        parent.mkdir(parents=True, exist_ok=True)
        git(parent, 'clone', str(self.remote), name)
        path = parent / name
        git(path, 'remote', 'set-head', 'origin', 'main')
        if age:
            self.age(path)
        return path

    def cli(self, *args, out=None, extra=()):
        cmd = [sys.executable, str(SCRIPT), *args]
        if args[0] in ('scan', 'preview', 'remove'):
            for name in self.accept:
                cmd += ['--accept-unreadable', name]
        if args[0] == 'scan':
            cmd += ['--home', str(self.home), '--temp-root', str(self.tmproot), '--out', str(out or self.out),
                    '--no-github', '--time-limit', '120', *extra]
        elif args[0] == 'preview':
            cmd += ['--home', str(self.home), '--temp-root', str(self.tmproot), '--no-github', *extra]
        elif args[0] == 'remove':
            # Removal takes its settings from the machine and its own command line, never from the plan.
            cmd += ['--no-github', '--trash-dir', str(self.trash), '--temp-root', str(self.tmproot), *extra]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=self.env)  # ubs:ignore - argument list, no shell, test-built args

    def latest_plan(self, out=None):
        plans = sorted((out or self.out).glob('scan-*.json'), key=os.path.getmtime)
        return plans[-1]

    def scan(self, *extra, out=None):
        res = self.cli('scan', out=out, extra=extra)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        plan = self.latest_plan(out)
        report = json.loads(plan.read_text())
        self.plan = plan
        self.report = report
        return {Path(r['path']).name: r for r in report['copies']}

    def remove(self, *ids, confirm=True, plan=None, extra=()):
        args = ['remove', '--plan', str(plan or self.plan), '--ids', *ids]
        if confirm:
            args.append('--confirm')
        return self.cli(*args, extra=extra)

    def remove_inprocess(self, *ids, plan=None, extra=()):
        argv = ['remove', '--plan', str(plan or self.plan), '--ids', *ids, '--confirm', '--no-github',
                '--trash-dir', str(self.trash), '--home', str(self.home), '--temp-root', str(self.tmproot), *extra]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = acs.main(argv)
        return rc, buf.getvalue()

    def codes(self, row):
        return {b['code'] for b in row.get('blockers', [])}

    def run_tool(self, *args, env=None):
        cmd = [sys.executable, str(SCRIPT), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env or self.env, timeout=300)  # ubs:ignore -- argv list

class SortingTest(Base):
    def test_dirty_copy_is_your_call(self):
        wt = self.worktree('dirty')
        (wt / 'new.txt').write_text('unsaved')
        self.age(wt)
        row = self.scan()['dirty']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('unsaved', row['why'])

    def test_clean_copy_on_remote_is_finished(self):
        self.worktree('clean')
        row = self.scan()['clean']
        self.assertEqual(row['group'], 'done', row['why'])

    def test_unpushed_commit_is_your_call(self):
        wt = self.worktree('local-only')
        self.commit(wt)
        self.age(wt)
        row = self.scan()['local-only']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('not on any remote', row['why'])

    def test_process_inside_is_in_use(self):
        wt = self.worktree('busy')
        proc = subprocess.Popen(['sleep', '60'], cwd=wt)  # ubs:ignore - fixed argument list, no shell
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        row = self.scan()['busy']
        self.assertEqual(row['group'], 'inuse', row['why'])

    def test_open_file_from_outside_is_in_use(self):
        wt = self.worktree('held')
        proc = subprocess.Popen([sys.executable, '-c', 'import sys,time; f=open(sys.argv[1]); time.sleep(60)',  # ubs:ignore - fixed argument list, no shell
                                 str(wt / 'a.txt')], cwd=self.base)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.5)  # let the interpreter open the file; not a correctness barrier
        row = self.scan()['held']
        self.assertEqual(row['group'], 'inuse', row['why'])

    def test_recent_owner_is_recent(self):
        wt = self.worktree('chatty')
        self.owner(wt, days_ago=2)
        row = self.scan()['chatty']
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertIn('Test chat', row['chat'])

    def test_archived_old_owner_does_not_block_finished(self):
        wt = self.worktree('old-chat')
        self.owner(wt, days_ago=2, archived=True)
        self.assertEqual(self.scan()['old-chat']['group'], 'done')

    def test_copy_folder_without_git_data_is_your_call(self):
        broken = self.repo / '.claude' / 'worktrees' / 'broken'
        (broken / '.claude').mkdir(parents=True)
        row = self.scan()['broken']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('missing or damaged', row['why'])

    def test_empty_git_marker_file_is_not_a_copy(self):
        cache = self.tmproot / 'tool-cache' / 'sdists'
        cache.mkdir(parents=True)
        (cache / '.git').write_text('')
        self.assertNotIn('sdists', self.scan())

    def test_ignored_file_is_your_call_and_named(self):
        (self.repo / '.git' / 'info' / 'exclude').write_text('valuable.db\n')
        wt = self.worktree('ignored')
        (wt / 'valuable.db').write_bytes(b'precious')
        self.age(wt)
        row = self.scan()['ignored']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('ignored', self.codes(row))
        self.assertIn('valuable.db', row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual((wt / 'valuable.db').read_bytes(), b'precious')

    def test_hidden_index_flags_are_your_call(self):
        for flag in ('--assume-unchanged', '--skip-worktree'):
            name = 'hidden' + flag.replace('-', '')
            wt = self.worktree(name)
            (wt / 'a.txt').write_text('changed but hidden')
            git(wt, 'update-index', flag, 'a.txt')
            self.assertEqual(git(wt, 'status', '--porcelain').stdout, '')  # status cannot see it
            self.age(wt)
        rows = self.scan()
        for name in ('hiddenassumeunchanged', 'hiddenskipworktree'):
            self.assertEqual(rows[name]['group'], 'decide', rows[name]['why'])
            self.assertIn('hidden', self.codes(rows[name]))
        res = self.remove(rows['hiddenskipworktree']['id'])
        self.assertEqual(res.returncode, 1)
        self.assertEqual((self.repo / '.claude/worktrees/hiddenskipworktree/a.txt').read_text(), 'changed but hidden')

    def test_submodule_is_your_call(self):
        git(self.repo, 'update-index', '--add', '--cacheinfo', f'160000,{head(self.repo)},sub')
        git(self.repo, 'commit', '-m', 'gitlink')
        git(self.repo, 'push', 'origin', 'main')
        self.worktree('withsub')
        row = self.scan()['withsub']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('submodules', self.codes(row))

    def test_clone_with_tag_only_commit_is_your_call(self):
        clone = self.clone(self.tmproot / 'job', age=False)
        self.commit(clone)
        git(clone, 'tag', 'keep-me')
        git(clone, 'reset', '--hard', 'origin/main')
        git(clone, 'reflog', 'expire', '--expire=now', '--all')
        self.age(clone)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('private-history', self.codes(row))

    def test_clone_reflog_only_commit_is_your_call(self):
        clone = self.clone(self.tmproot / 'job', age=False)
        self.commit(clone)
        git(clone, 'reset', '--hard', 'origin/main')
        self.age(clone)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('private-history', self.codes(row))


class DiscoveryTest(Base):
    def test_temp_discovery_ignores_only_native_proven_empty_system_entry(self):
        from types import SimpleNamespace

        self.worktree('candidate')
        suspect = self.tmproot / 'opaque'
        suspect.mkdir()
        real_iterdir = Path.iterdir
        real_lstat = Path.lstat
        current = dict(st_dev=1, st_ino=42, st_uid=0, st_mode=stat.S_IFDIR,
                       st_ctime_ns=1, st_mtime_ns=1)

        for label, attributes, mutation, expected in (
            ('empty', (1, 42, 0, 0), {}, 'done'),
            ('nonempty', (1, 42, 1, 0), {}, 'decide'),
            ('mount', (1, 42, 0, 1), {}, 'decide'),
            ('unsupported', None, {}, 'decide'),
            ('swapped-during-query', (1, 999, 0, 0), {}, 'decide'),
            ('replaced', (1, 42, 0, 0), {'st_ino': 43}, 'decide'),
            ('created-entry', (1, 42, 0, 0), {'st_ctime_ns': 2}, 'decide'),
            ('user-owned', (1, 42, 0, 0), {'opening_uid': 501}, 'decide'),
        ):
            with self.subTest(label=label):
                first = dict(current, st_uid=mutation.get('opening_uid', 0))
                last = dict(first, **{k: v for k, v in mutation.items() if k != 'opening_uid'})
                queried = False

                def metadata(path):
                    return SimpleNamespace(**(last if queried else first)) if path == suspect else real_lstat(path)

                def native_attributes(path):
                    nonlocal queried
                    self.assertEqual(path, suspect)
                    queried = True
                    return attributes

                def permission_limited_list(path):
                    if path == suspect and not (queried and mutation):
                        raise PermissionError(13, 'permission denied')
                    return real_iterdir(path)

                real_access = os.access
                with mock.patch.object(Path, 'lstat', metadata), \
                        mock.patch.object(Path, 'iterdir', permission_limited_list), \
                        mock.patch.object(acs.sys, 'platform', 'darwin'), \
                        mock.patch.object(acs.os, 'access',
                                          lambda path, *a: False if path == suspect else real_access(path, *a)), \
                        mock.patch.object(acs.os, 'getuid', return_value=501), \
                        mock.patch.object(acs.os, 'geteuid', return_value=501), \
                        mock.patch.object(acs, 'mac_directory_attributes', side_effect=native_attributes), \
                        mock.patch.object(acs, 'process_evidence', return_value=acs.ProcEvidence('ok')):
                    cfg = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False)
                    report = acs.do_scan(cfg)
                candidate = next(row for row in report['copies'] if row['name'] == 'candidate')
                self.assertEqual(candidate['group'], expected, candidate['why'])

    @unittest.skipUnless(sys.platform == 'darwin', 'requires the macOS directory metadata interface')
    def test_native_directory_metadata_counts_files_and_does_not_follow_aliases(self):
        directory = self.tmproot / 'native'
        directory.mkdir()
        info = directory.stat()
        self.assertEqual(acs.mac_directory_attributes(directory), (info.st_dev, info.st_ino, 0, 0))
        (directory / '.hidden').touch()
        self.assertEqual(acs.mac_directory_attributes(directory), (info.st_dev, info.st_ino, 1, 0))
        alias = self.tmproot / 'alias'
        alias.symlink_to(directory)
        self.assertIsNone(acs.mac_directory_attributes(alias))

    def test_temp_clone_found_and_clean_clone_finished_and_trashed(self):
        clone = self.clone(self.tmproot / 'job')
        row = self.scan()['proj']
        self.assertEqual(row['kind'], 'Temp folder')
        self.assertEqual(row['group'], 'done', row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(clone.exists())
        self.assertEqual(len(list(self.trash.iterdir())), 1)

    def test_claude_named_temp_clone_found_but_claude_scratch_skipped(self):
        self.clone(self.tmproot / 'claude-job', 'jobclone')
        self.clone(self.tmproot / 'claude-1234', 'scratchclone')
        rows = self.scan()
        self.assertIn('jobclone', rows)
        self.assertNotIn('scratchclone', rows)

    def test_symlink_to_main_checkout_is_not_followed(self):
        wtdir = self.repo / '.claude' / 'worktrees'
        wtdir.mkdir(parents=True)
        os.symlink(self.repo, wtdir / 'evil')
        os.symlink(self.repo, self.tmproot / 'evil2')
        rows = self.scan()
        self.assertNotIn('evil', rows)
        self.assertNotIn('evil2', rows)
        self.assertFalse([r for r in rows.values() if r['path'] == str(self.repo)])
        self.assertTrue(self.report['leftovers']['skipped_links'])

    def test_repo_with_external_worktree_is_never_removable(self):
        seed = self.clone(self.tmproot / 'job', 'seed', age=False)
        elsewhere = self.base / 'elsewhere' / 'wt'
        git(seed, 'worktree', 'add', '--detach', str(elsewhere))
        self.commit(elsewhere)
        self.age(elsewhere)
        self.age(seed)
        rows = self.scan()
        self.assertIn('dependents', self.codes(rows['seed']), rows['seed']['why'])
        self.assertEqual(rows['seed']['group'], 'decide')
        self.assertEqual(rows['wt']['group'], 'decide', rows['wt']['why'])
        res = self.remove(rows['seed']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue((seed / '.git').is_dir())

    def test_repo_under_explicit_root_seeds_worktree_elsewhere(self):
        root = self.base / 'projects'
        other = root / 'r'
        other.mkdir(parents=True)
        git(other, 'clone', str(self.remote), '.')
        far = self.base / 'far' / 'w1'
        git(other, 'worktree', 'add', '-b', 'w1', str(far))
        self.age(far)
        rows = self.scan('--root', str(root))
        self.assertIn('w1', rows)
        self.assertNotIn('r', rows)  # the main checkout is never a copy

    def test_worktree_path_with_newline_is_parsed(self):
        odd = self.base / 'far' / 'odd\nname'
        git(self.repo, 'worktree', 'add', '-b', 'oddname', str(odd))
        self.age(odd)
        rows = self.scan()
        self.assertIn('odd\nname', rows)
        self.assertEqual(rows['odd\nname']['group'], 'done', rows['odd\nname']['why'])

    def test_case_variant_owner_path_matches_on_case_insensitive_volume(self):
        probe = self.base / 'CaseProbe'
        probe.mkdir()
        if not (self.base / 'caseprobe').exists():
            self.skipTest('case-sensitive filesystem')
        wt = self.worktree('casey')
        self.owner(str(wt).replace('/casey', '/CASEY'), days_ago=2)
        self.assertEqual(self.scan()['casey']['group'], 'recent')

    def test_cursor_worktrees_are_found(self):
        cur = self.home / '.cursor' / 'worktrees' / 'task-1'
        cur.mkdir(parents=True)
        far = cur / 'proj'
        git(self.repo, 'worktree', 'add', '-b', 'cursor-task', str(far))
        self.age(far)
        rows = self.scan()
        self.assertEqual(rows['proj']['kind'], 'Cursor')
        stores = {s['name'] for s in self.report['stores']}
        self.assertIn('Cursor worktrees', stores)
        self.assertIn('Codex thread records', stores)


class CloseoutPreviewTest(Base):
    def setUp(self):
        super().setUp()
        self.policy = self.home / '.config' / 'agent-copy-sort' / 'settings.json'
        self.policy.parent.mkdir(parents=True)

    def protect(self, *paths):
        self.policy.write_text(json.dumps({'protected_paths': [str(p) for p in paths]}))

    def preview_inprocess(self, path):
        args = ['preview', str(path), '--home', str(self.home), '--temp-root', str(self.tmproot), '--no-github']
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = acs.main(args)
        return rc, buf.getvalue()

    def test_preview_checks_exact_copy_without_creating_or_pruning_evidence(self):
        wt = self.worktree('closing')
        self.worktree('closing-sibling')
        out = self.home / '.local' / 'state' / 'agent-copy-sort'
        out.mkdir(parents=True)
        old = out / 'scan-20240101-010101-ffffff.json'
        old.write_text('older scan evidence')
        os.utime(old, (1, 1))
        history = out / 'history.json'
        history.write_text('existing history')
        first = self.cli('preview', str(wt))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn('Eligible at this check:', first.stdout)
        self.assertNotIn('closing-sibling', first.stdout)
        self.assertEqual({f.name: f.read_text() for f in out.iterdir()},
                         {old.name: 'older scan evidence', history.name: 'existing history'})
        self.assertFalse(self.out.exists())
        self.assertIn('closing-sibling', git(self.repo, 'worktree', 'list').stdout)
        self.commit(wt)
        held = self.cli('preview', str(wt))
        self.assertEqual(held.returncode, 1, held.stdout + held.stderr)
        self.assertIn('Held:', held.stdout)
        self.assertTrue(wt.is_dir())

    def test_preview_holds_an_unknown_copy_or_a_subdirectory(self):
        wt = self.worktree('exact')
        (wt / 'subdir').mkdir()
        for target in (wt / 'subdir', self.repo):
            res = self.cli('preview', str(target))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn('exact path', res.stderr)

    def test_protect_nested_path_through_symlink_and_keep_unrelated_copy_eligible(self):
        wt = self.worktree('protected')
        alias = self.home / 'workspace-link'
        alias.symlink_to(wt, target_is_directory=True)
        self.protect('~/workspace-link/a.txt')
        self.worktree('unrelated')
        rows = self.scan()
        self.assertIn('protected-path', self.codes(rows['protected']))
        self.assertEqual(rows['unrelated']['group'], 'done')
        preview = self.cli('preview', str(wt))
        self.assertEqual(preview.returncode, 1, preview.stdout + preview.stderr)
        self.assertIn('protected_paths', preview.stdout)
        edited = json.loads(self.plan.read_text())
        edited['copies'][0]['group'] = 'done'
        self.plan.write_text(json.dumps(edited))
        denied = self.remove(rows['protected']['id'])
        self.assertEqual(denied.returncode, 1, denied.stdout + denied.stderr)
        self.assertIn('protected_paths', denied.stdout)
        self.assertTrue((wt / 'a.txt').is_file())

    def test_protected_link_inside_an_aliased_copy_is_kept(self):
        outside = self.home / 'outside'
        outside.write_text('retained target')
        (self.repo / 'link').symlink_to(outside)
        git(self.repo, 'add', 'link')
        git(self.repo, 'commit', '-m', 'publish link')
        git(self.repo, 'push', 'origin', 'main')
        wt = self.worktree('linked-entry')
        alias = self.home / 'alias'
        alias.symlink_to(wt, target_is_directory=True)

        row = self.scan()['linked-entry']
        self.assertEqual(row['group'], 'done', row['why'])

        def add_protection(step, _row):
            if step == 'live':
                self.protect(alias / 'link')

        with mock.patch.object(acs, '_after_slow_step', add_protection):
            rc, out = self.remove_inprocess(row['id'])
        self.assertEqual(rc, 1, out)
        self.assertIn('settings changed', out)
        row = self.scan()['linked-entry']
        self.assertIn('protected-path', self.codes(row))
        preview = self.cli('preview', str(wt))
        self.assertEqual(preview.returncode, 1, preview.stdout + preview.stderr)
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn('protected_paths', res.stdout)
        self.assertTrue((wt / 'link').is_symlink())
        self.assertEqual(outside.read_text(), 'retained target')

    def test_protected_ancestor_keeps_a_linked_copy(self):
        wt = self.worktree('protected-parent')
        self.protect(wt.parent)
        self.assertIn('protected-path', self.codes(self.scan()['protected-parent']))

    def test_removal_refuses_policy_added_or_removed_since_scan(self):
        wt = self.worktree('configuration-change')
        row = self.scan()['configuration-change']
        self.protect(wt)
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('protected_paths changed', res.stderr)
        protected_row = self.scan()['configuration-change']
        self.policy.unlink()
        res = self.remove(protected_row['id'])
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('protected_paths changed', res.stderr)
        self.assertTrue(wt.exists())

    def test_symlink_retargeted_during_live_check_prevents_removal(self):
        wt = self.worktree('retarget')
        alias = self.home / 'alias'
        retained = self.home / 'retained'
        retained.mkdir()
        alias.symlink_to(retained, target_is_directory=True)
        self.protect(alias)
        row = self.scan()['retarget']
        self.assertEqual(row['group'], 'done', row['why'])

        def retarget(step, _row):
            if step == 'live':
                alias.unlink()
                alias.symlink_to(wt, target_is_directory=True)

        with mock.patch.object(acs, '_after_slow_step', retarget):
            rc, out = self.remove_inprocess(row['id'])
        self.assertEqual(rc, 1, out)
        self.assertIn('settings changed', out)
        self.assertTrue(wt.exists())

    def test_untrusted_protection_settings_stop_preview_without_cache_flag(self):
        wt = self.worktree('untrusted')
        self.protect(wt)
        self.policy.chmod(0o666)
        res = self.cli('preview', str(wt))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('can be changed by other users', res.stderr)

    def test_failed_discovery_refuses_scan_classification_preview_and_removal(self):
        wt = self.worktree('directory-error')
        row = self.scan()['directory-error']
        real_iterdir = Path.iterdir

        def broken(path):
            if path == self.tmproot:
                raise PermissionError(13, 'permission denied')
            return real_iterdir(path)

        with mock.patch.object(Path, 'iterdir', broken):
            cfg = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False)
            report = acs.do_scan(cfg)
            self.assertIn('discovery-incomplete', self.codes(report['copies'][0]))
            rc, out = self.preview_inprocess(wt)
            self.assertEqual(rc, 1, out)
            self.assertIn('discovery was incomplete', out)
            rc, out = self.remove_inprocess(row['id'])
            self.assertEqual(rc, 1, out)
            self.assertIn('could not all be listed', out)
        self.assertTrue(wt.exists())

    def test_worktree_list_warning_holds_preview_and_new_borrower_holds_removal(self):
        clone = self.clone(self.tmproot, 'lender')
        row = self.scan()['lender']
        orig_git = acs.git

        def warn(path, *args, **kwargs):
            result = orig_git(path, *args, **kwargs)
            if str(path) == str(clone / '.git') and args[:2] == ('worktree', 'list'):
                return acs.Res(0, result.out, 'warning: incomplete worktree list')
            return result

        with mock.patch.object(acs, 'git', warn):
            rc, out = self.preview_inprocess(clone)
            self.assertEqual(rc, 1, out)
            self.assertIn('Could not fully list', out)

        borrower = self.tmproot / 'borrower'

        def add_borrower(step, _row):
            if step == 'live':
                git(self.base, 'clone', '--shared', str(clone), str(borrower))

        with mock.patch.object(acs, '_after_slow_step', add_borrower):
            rc, out = self.remove_inprocess(row['id'])
        self.assertEqual(rc, 1, out)
        self.assertIn('final check', out)
        self.assertTrue(clone.exists())
        self.assertTrue(borrower.exists())

    def test_unexpected_successful_listings_hold_preview(self):
        wt = self.worktree('partial-list')
        recorded = 'p123\0cfixture\0\nfcwd\0n/fixture/known\0\n'
        for output in ('unexpected output\n', recorded + 'p456\0cfixture\0\n',
                       recorded + 'p456\0cfixture\0\nf1\0n/fixture/file\0\n'):
            with mock.patch.object(acs.shutil, 'which', return_value='/usr/sbin/lsof'), \
                    mock.patch.object(acs, 'run', return_value=acs.Res(0, output)):
                ev = acs.process_evidence(platform_name='darwin')
            self.assertEqual(ev.state, 'incomplete')
            with mock.patch.object(acs, 'process_evidence', return_value=ev):
                rc, out = self.preview_inprocess(wt)
            self.assertEqual(rc, 1, out)
        git_result = acs.git(self.repo, 'worktree', 'list', '--porcelain', '-z')
        self.assertTrue(acs.parse_worktree_list(git_result.out))
        for malformed in (git_result.out + f'HEAD {head(wt)}\0\0', git_result.out.replace('\0\0', '\0', 1)):
            self.assertIsNone(acs.parse_worktree_list(malformed))

    def test_shared_borrower_with_git_pointer_under_root_preserves_lender(self):
        lender = self.clone(self.tmproot, 'lender')
        projects = self.base / 'projects'
        projects.mkdir()
        borrower = projects / 'borrower'
        separate = self.base / 'separate.git'
        git(projects, 'clone', '--shared', '--separate-git-dir', str(separate), str(lender), str(borrower))
        rows = self.scan('--root', str(projects))
        self.assertIn('dependents', self.codes(rows['lender']))
        args = ('--root', str(projects))
        preview = self.cli('preview', str(lender), extra=args)
        self.assertEqual(preview.returncode, 1, preview.stdout + preview.stderr)
        res = self.remove(rows['lender']['id'], extra=args)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertTrue((lender / '.git').is_dir())

    def test_unreadable_owner_store_is_not_considered_absent(self):
        wt = self.worktree('owner-store')
        real_stat = os.stat

        def denied(path, *args, **kwargs):
            if Path(path) == self.home / '.claude' / 'projects':
                raise PermissionError(13, 'permission denied')
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(acs.os, 'stat', denied):
            rc, out = self.preview_inprocess(wt)
        self.assertEqual(rc, 1, out)
        self.assertIn('discovery was incomplete', out)

    def test_successful_lsof_with_warning_is_incomplete(self):
        with mock.patch.object(acs.shutil, 'which', return_value='/usr/sbin/lsof'), \
                mock.patch.object(acs, 'run', return_value=acs.Res(
                    0, 'p123\0cfixture\0\nfcwd\0n/fixture/known\0\n', 'lsof: WARNING: incomplete output')):
            ev = acs.process_evidence(platform_name='darwin')
        self.assertEqual(ev.state, 'incomplete')
        self.assertEqual(ev.inside('/fixture'), ['fixture(123)'])
        wt = self.worktree('process-warning')
        with mock.patch.object(acs, 'process_evidence', return_value=ev):
            rc, out = self.preview_inprocess(wt)
        self.assertEqual(rc, 1, out)
        self.assertIn('Running programs could not be checked', out)


class OwnerRecordsTest(Base):
    def make_codex(self, rows, name='state_5.sqlite'):
        codex = self.home / '.codex'
        codex.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(codex / name)
        con.execute('pragma journal_mode=wal')
        con.execute('create table threads (id text, cwd text, title text, archived int, updated_at)')
        con.executemany('insert into threads values (?,?,?,?,?)', rows)
        con.commit()
        return con  # kept open so the WAL file stays in place

    def test_codex_wal_records_and_malformed_rows(self):
        wt = self.worktree('codexed')
        con = self.make_codex([('t1', str(wt), 'Codex task\nmore', 0, int(time.time() - 86400 * 2)),
                               ('t2', str(wt), 'bad', 0, 'not-a-number')])
        self.addCleanup(con.close)
        row = self.scan()['codexed']
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertIn('Codex: Codex task', row['chat'])
        # A malformed record is uncertainty, not a warning to skip past.
        self.assertIn('owners-incomplete', self.codes(row))
        self.assertTrue(any('Codex thread record could not be used' in w for w in self.report['warnings']))

    def test_unreadable_codex_db_blocks_finished(self):
        self.worktree('clean2')
        codex = self.home / '.codex'
        codex.mkdir(parents=True)
        (codex / 'state_5.sqlite').write_bytes(b'this is not a database' * 100)
        row = self.scan()['clean2']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))

    def test_malformed_desktop_record_is_uncertainty(self):
        wt = self.worktree('desk')
        self.owner(wt, days_ago=2)
        d = self.home / 'Library/Application Support/Claude/claude-code-sessions/a/b'
        (d / 'local_bad.json').write_text('[1, 2]')
        (d / 'local_bad2.json').write_text(json.dumps({'cwd': str(wt), 'lastActivityAt': 'yesterday'}))
        row = self.scan()['desk']
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))
        self.assertTrue(any('Claude desktop session record could not be used' in w for w in self.report['warnings']))

    def test_only_owner_record_malformed_blocks_finished(self):
        wt = self.worktree('lonely')
        d = self.home / 'Library/Application Support/Claude/claude-code-sessions/a/b'
        d.mkdir(parents=True)
        (d / 'local_bad.json').write_text(json.dumps({'cwd': str(wt), 'lastActivityAt': 1, 'isArchived': 'no'}))
        row = self.scan()['lonely']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(wt.exists())

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root can read any folder')
    def test_unlistable_owner_folder_blocks_finished(self):
        wt = self.worktree('unlisted')
        d = self.home / 'Library/Application Support/Claude/claude-code-sessions/a'
        d.mkdir(parents=True)
        os.chmod(d, 0)
        self.addCleanup(os.chmod, d, 0o700)
        row = self.scan()['unlisted']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))
        self.assertTrue(wt.exists())

    def test_transcript_without_cwd_in_first_64k_is_read_further(self):
        wt = self.worktree('longcli')
        t = self.home / '.claude' / 'projects' / 'p' / 'long.jsonl'
        t.parent.mkdir(parents=True)
        t.write_text(json.dumps({'type': 'summary', 'text': 'x' * 70000}) + '\n'
                     + json.dumps({'type': 'user', 'cwd': str(wt)}) + '\n')
        stamp = time.time() - 2 * 86400
        os.utime(t, (stamp, stamp))
        nocwd = t.with_name('nocwd.jsonl')
        nocwd.write_text(json.dumps({'type': 'summary'}) + '\n')
        row = self.scan()['longcli']
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))

    def test_busy_codex_database_stops_at_the_time_limit(self):
        codex = self.home / '.codex'
        codex.mkdir(parents=True)
        db = codex / 'state_5.sqlite'
        con = sqlite3.connect(db, isolation_level=None)
        con.execute('create table threads (id text, cwd text, title text, archived int, updated_at)')
        con.execute('begin exclusive')
        self.addCleanup(con.close)
        cfg = acs.Config(home=self.home, github=False, time_limit=1)
        start = time.monotonic()
        acs.load_owners(cfg)
        self.assertLess(time.monotonic() - start, 5)
        self.assertTrue(any('Codex thread records' in p for p in cfg.owner_problems), cfg.owner_problems)

    def test_claude_cli_transcript_is_an_owner(self):
        wt = self.worktree('cli')
        t = self.home / '.claude' / 'projects' / 'p' / 'abc.jsonl'
        t.parent.mkdir(parents=True)
        t.write_text(json.dumps({'type': 'user', 'cwd': str(wt)}) + '\n')
        stamp = time.time() - 2 * 86400
        os.utime(t, (stamp, stamp))
        row = self.scan()['cli']
        self.assertEqual(row['group'], 'recent', row['why'])

    def test_codex_home_environment_is_respected(self):
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.base / 'cx')}):
            cfg = acs.Config(home=None, github=False)
        self.assertEqual(str(cfg.codex_home), str(self.base / 'cx'))


class RemovalSafetyTest(Base):
    def test_remove_refuses_copy_that_became_dirty(self):
        wt = self.worktree('changes-later')
        row = self.scan()['changes-later']
        self.assertEqual(row['group'], 'done', row['why'])
        (wt / 'late.txt').write_text('new work')
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn('refused', res.stdout)
        self.assertTrue((wt / 'late.txt').exists())

    def test_remove_finished_worktree_keeps_branch(self):
        wt = self.worktree('finished')
        row = self.scan()['finished']
        dry = self.remove(row['id'], confirm=False)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertTrue(wt.exists(), 'a run without --confirm must not remove anything')
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(wt.exists())
        self.assertIn('finished', git(self.repo, 'branch', '--list', 'finished').stdout)
        receipts = list(self.out.glob('remove-receipt-*.json'))
        self.assertTrue(receipts)
        self.assertEqual(stat.S_IMODE(os.stat(receipts[0]).st_mode), 0o600)

    def test_process_check_failure_blocks_removal(self):
        self.worktree('pc')
        row = self.scan()['pc']
        self.assertEqual(row['group'], 'done')
        for state in ('failed', 'unavailable', 'incomplete'):
            with mock.patch.object(acs, 'process_evidence', lambda *a, **k: acs.ProcEvidence(state, {}, 'mock')):
                rc, out = self.remove_inprocess(row['id'])
            self.assertEqual(rc, 1, out)
            self.assertIn('could not be checked', out)
        self.assertTrue((self.repo / '.claude/worktrees/pc').exists())

    def test_lsof_failure_is_not_an_empty_result(self):
        with mock.patch.object(acs.shutil, 'which', return_value='/usr/sbin/lsof'), \
                mock.patch.object(acs, 'run', return_value=acs.Res(-1, '', 'timed out')):
            ev = acs.process_evidence(platform_name='darwin')
        self.assertEqual(ev.state, 'failed')
        with mock.patch.object(acs.shutil, 'which', return_value='/usr/sbin/lsof'), \
                mock.patch.object(acs, 'run', return_value=acs.Res(1, '', 'lsof: error')):
            self.assertEqual(acs.process_evidence(platform_name='darwin').state, 'failed')

    def test_unreadable_same_user_proc_entry_is_incomplete(self):
        proc = self.base / 'proc'
        (proc / '4242' / 'fd').mkdir(parents=True)
        (proc / '4242' / 'comm').write_text('agent\n')
        with mock.patch.object(acs, '_readlink', side_effect=PermissionError('denied')):
            self.assertEqual(acs.process_evidence(str(proc), 'linux').state, 'incomplete')
        with mock.patch.object(acs, '_readlink', side_effect=FileNotFoundError('exited')):
            self.assertEqual(acs.process_evidence(str(proc), 'linux').state, 'ok')

    def test_accepted_unreadable_name_is_explicit(self):
        proc = self.base / 'proc'
        for pid, comm in (('4242', 'helper'), ('4243', 'agent')):
            (proc / pid / 'fd').mkdir(parents=True)
            (proc / pid / 'comm').write_text(comm + '\n')
        with mock.patch.object(acs, '_readlink', side_effect=PermissionError('denied')), \
                mock.patch.object(acs, 'ACCEPT_UNREADABLE', {'helper'}):
            ev = acs.process_evidence(str(proc), 'linux')
        self.assertEqual(ev.state, 'incomplete')
        self.assertIn('agent(4243)', ev.detail)
        self.assertNotIn('helper(4242)', ev.detail)
        self.assertEqual(ev.accepted, ['helper(4242)'])
        with mock.patch.object(acs, '_readlink', side_effect=PermissionError('denied')), \
                mock.patch.object(acs, 'ACCEPT_UNREADABLE', {'helper', 'agent'}):
            self.assertEqual(acs.process_evidence(str(proc), 'linux').state, 'ok')

    def test_each_target_is_rechecked_right_before_removal(self):
        first = self.worktree('first')
        second = self.worktree('second')
        rows = self.scan()
        procs = []

        def barrier(index, entry):
            if index == 1:  # after the first copy is handled, before the second is re-checked
                procs.append(subprocess.Popen(['sleep', '60'], cwd=second))  # ubs:ignore -- fixed argument list, shell=False

        with mock.patch.object(acs, '_before_target', barrier):
            rc, out = self.remove_inprocess(rows['first']['id'], rows['second']['id'])
        for p in procs:
            p.kill()
            p.wait()
        self.assertEqual(rc, 1, out)
        self.assertFalse(first.exists(), out)
        self.assertTrue(second.exists(), out)
        self.assertIn('running program', out)

    def test_replaced_folder_is_refused(self):
        wt = self.worktree('swap')
        row = self.scan()['swap']
        self.assertEqual(row['group'], 'done')
        os.rename(wt, str(wt) + '-moved')
        git(wt.parent, 'clone', str(self.remote), 'swap')
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('replaced', res.stdout)
        self.assertTrue((wt / '.git').is_dir())

    def test_moved_detached_head_is_refused(self):
        self.commit(self.repo, 'c.txt', 'c', 'second')
        git(self.repo, 'push', 'origin', 'main')
        wt = self.worktree('det', detach='HEAD~1')
        row = self.scan()['det']
        self.assertEqual(row['group'], 'done', row['why'])
        git(wt, 'checkout', '--detach', 'main')
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('head changed', res.stdout, res.stderr)
        self.assertTrue(wt.exists())

    def test_stale_cached_remote_ref_is_refused_by_live_check(self):
        wt = self.worktree('gone')
        self.commit(wt)
        git(wt, 'push', '-u', 'origin', 'gone')
        self.age(wt)
        row = self.scan()['gone']
        self.assertEqual(row['group'], 'done', row['why'])
        git(self.remote, 'update-ref', '-d', 'refs/heads/gone')  # the server forgets it; the cache does not
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('not on the remote right now', res.stdout)
        self.assertTrue(wt.exists())

    def test_edited_plan_cannot_redirect_or_promote(self):
        clean = self.worktree('okay')
        dirty = self.worktree('notokay')
        (dirty / 'work.txt').write_text('real work')
        self.age(dirty)
        rows = self.scan()
        plan = json.loads(self.plan.read_text())
        for c in plan['copies']:
            if c['path'] == str(clean):
                c['path'] = str(dirty)  # approved id now points at another copy
            if Path(c['path']).name == 'notokay':
                c['group'] = 'done'  # a reviewer "moved it to finished" by editing JSON
        os.chmod(self.plan, 0o600)
        self.plan.write_text(json.dumps(plan))
        res = self.remove(rows['okay']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('id does not match', res.stdout)
        res = self.remove(rows['notokay']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue((dirty / 'work.txt').exists())
        self.assertTrue(clean.exists())

    def test_second_scan_keeps_first_plan(self):
        wt = self.worktree('twice')
        row = self.scan()['twice']
        first = self.plan
        time.sleep(1.1)
        self.scan()
        self.assertNotEqual(first, self.plan)
        self.assertEqual(json.loads(first.read_text())['plan_id'], row and json.loads(first.read_text())['plan_id'])
        res = self.remove(row['id'], plan=first)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(wt.exists())
        self.assertEqual(stat.S_IMODE(os.stat(first).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.out).st_mode), 0o700)

    def test_unsafe_output_folders_are_refused(self):
        real_dir = self.base / 'realout'
        real_dir.mkdir()
        os.symlink(real_dir, self.base / 'linkout')
        res = self.cli('scan', out=self.base / 'linkout')
        self.assertEqual(res.returncode, 2, res.stderr)
        shared = self.base / 'shared'
        shared.mkdir()
        os.chmod(shared, 0o777)
        res = self.cli('scan', out=shared)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertFalse(list(shared.iterdir()))

    def test_git_query_failure_is_unknown_not_zero(self):
        wt = self.worktree('flaky')
        real_git = acs.git

        def failing(path, *args, **kw):
            if args and args[0] == 'rev-list':
                return acs.Res(128, '', 'fatal: bad object')
            return real_git(path, *args, **kw)

        cfg = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False)
        with mock.patch.object(acs, 'git', failing):
            f = acs.git_facts(str(wt), cfg)
        self.assertIn('commits not on a remote', f['unknown'])
        row = {'path': str(wt), 'git': f, 'owners': [], 'processes': [], 'pr': {'state': 'off', 'items': []},
               'proc_state': 'ok'}
        group, why = acs.classify(row, cfg)
        self.assertEqual(group, 'decide', why)
        self.assertIn('failed', why)

    def test_fsmonitor_helper_is_not_run(self):
        wt = self.worktree('fsm')
        marker = self.base / 'fsmonitor-ran'
        hook = self.base / 'hook.sh'
        hook.write_text(f'#!/bin/sh\ntouch {marker}\nexit 1\n')
        os.chmod(hook, 0o755)
        git(self.repo, 'config', 'core.fsmonitor', str(hook))
        self.age(wt)
        self.scan()
        self.assertFalse(marker.exists(), 'scan ran the repository fsmonitor helper')
        git(wt, 'status', check=False)  # control: plain git status does run it
        self.assertTrue(marker.exists(), 'control failed: this git never runs fsmonitor helpers')

    def test_local_filter_config_is_not_inspected(self):
        wt = self.worktree('filt')
        git(self.repo, 'config', 'filter.x.clean', 'cat')
        row = self.scan()['filt']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('helpers', self.codes(row))
        self.assertTrue(wt.exists())

    def test_time_budget_stops_work(self):
        clock = [0.0]
        b = acs.Budget(10, clock=lambda: clock[0])
        marker = self.base / 'should-not-exist'
        clock[0] = 11
        res = acs.run(['touch', str(marker)], budget=b)
        self.assertEqual(res.rc, -2)
        self.assertFalse(marker.exists())
        self.assertEqual(b.cap(30), -1)
        wt = self.worktree('late')
        cfg = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False, time_limit=0)
        rows = acs.inspect_copies({str(wt): 'Claude Code'}, cfg, [], acs.ProcEvidence('ok'))
        self.assertEqual(rows[0]['group'], 'decide')


class PullRequestEvidenceTest(Base):
    def row(self, prs, complete=True, head='b' * 40):
        f = {'ok': True, 'unknown': [], 'branch': 'feat', 'head': head, 'remotes': {'origin': 'git@github.com:o/r.git'},
             'slug': 'o/r', 'has_remote': True, 'unpushed': 2, 'in_default': False, 'branch_on_remote': True,
             'private_unpublished': 0, 'standalone': False, 'worktree': True, 'changed': 0, 'ignored': 0,
             'hidden': 0, 'last_touch': time.time() - 30 * 86400, 'risk_inspect': [], 'risk_remote': []}
        r = {'path': str(self.base / 'nowhere'), 'git': f, 'owners': [], 'processes': [], 'proc_state': 'ok'}
        acs.attach_prs(r, prs, complete, r['path'])
        return r

    def cfg(self):
        c = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False)
        c.github = True
        return c

    def test_merged_pr_never_overrides_later_commits(self):
        r = self.row([{'headRefName': 'feat', 'state': 'MERGED', 'number': 7, 'title': 't',
                       'headRefOid': 'a' * 40, 'isCrossRepository': False}])
        group, why = acs.classify(r, self.cfg())
        self.assertEqual(group, 'decide', why)
        self.assertIn('merged earlier', why)

    def test_merged_pr_with_exact_head_is_proof(self):
        r = self.row([{'headRefName': 'feat', 'state': 'MERGED', 'number': 7, 'title': 't',
                       'headRefOid': 'b' * 40, 'isCrossRepository': False}])
        self.assertEqual(acs.classify(r, self.cfg())[0], 'done')

    def test_fork_pr_with_same_branch_name_is_not_proof(self):
        r = self.row([{'headRefName': 'feat', 'state': 'MERGED', 'number': 9, 'title': 't',
                       'headRefOid': 'b' * 40, 'isCrossRepository': True}])
        self.assertEqual(acs.classify(r, self.cfg())[0], 'decide')

    def test_truncated_pr_list_is_incomplete(self):
        r = self.row([], complete=False)
        r['git']['unpushed'] = 0
        group, why = acs.classify(r, self.cfg())
        self.assertEqual(r['pr']['state'], 'incomplete')
        self.assertEqual(group, 'decide', why)
        self.assertIn('pr-unknown', self.codes(r))


class ReportPrivacyTest(Base):
    def test_page_is_private_offline_and_script_safe(self):
        wt = self.worktree('page')
        self.owner(wt, days_ago=9, title='x <!--<script> y </script>')
        self.scan()
        page = next(self.out.glob('report-*.html')).read_text()
        self.assertNotIn('http://', page)
        self.assertNotIn('https://', page)
        data = page.split('const ROWS=', 1)[1].split(';\n', 1)[0]
        self.assertNotIn('<', data)
        self.assertIn('\\u003c!--\\u003cscript>', data)
        self.assertIn('Private to this computer', page)
        self.assertEqual(stat.S_IMODE(os.stat(next(self.out.glob('report-*.html'))).st_mode), 0o600)

    def test_shareable_page_contains_no_private_strings(self):
        wt = self.worktree('secretname-xyz')
        (wt / 'secretfile-abc.txt').write_text('x')
        self.age(wt)
        self.owner(wt, days_ago=9, title='SECRET-TITLE-123')
        rows = self.scan('--redact')
        page = next(self.out.glob('report-*-shareable.html')).read_bytes()
        for seed in ('secretname-xyz', 'secretfile-abc', 'SECRET-TITLE-123', rows['secretname-xyz']['id'],
                     str(self.base)):
            self.assertNotIn(seed.encode(), page, seed)
        self.assertIn(b'Shareable copy', page)

    def test_trash_fallback_passes_path_as_argument(self):
        path = '/tmp/odd "name\\ é'
        with mock.patch.object(acs.sys, 'platform', 'darwin'), mock.patch.object(acs.os.path, 'exists', return_value=False):
            cmds = acs.trash_commands(path)
        osa = cmds[-1]
        self.assertEqual(osa[0], 'osascript')
        self.assertEqual(osa[-1], path)
        self.assertFalse(any(path in part for part in osa[:-1]))


TAG = 'Signature: 8a477f597d28d172789f06886806bc55\n# a cache\n'


class CacheAllowlistTest(Base):
    def setUp(self):
        super().setUp()
        (self.repo / '.git' / 'info' / 'exclude').write_text(
            '__pycache__/\n.pytest_cache/\n.ruff_cache/\n.mypy_cache/\n.next/\nnode_modules/\n.venv/\nvenv/\n'
            'build-cache/\nvaluable.db\n.env\n')

    def cached_worktree(self, name, cache, files, age=True):
        wt = self.worktree(name, age=False)
        for rel, text in files.items():
            p = wt / cache / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        if age:
            self.age(wt)
        return wt

    KINDS = {
        'k-pycache': ('pkg/__pycache__', {'m.cpython-311.pyc': 'x'}),
        'k-pytest': ('.pytest_cache', {'v/cache/lastfailed': '{}'}),
        'k-ruff': ('.ruff_cache', {'0.6.9/1': 'x'}),
        'k-mypy': ('.mypy_cache', {'3.11/m.json': '{}'}),
        'k-next': ('.next', {'build/a.js': 'x'}),
        'k-node': ('node_modules', {'left-pad/index.js': 'x'}),
        'k-venv': ('.venv', {'pyvenv.cfg': 'home = /usr', 'lib/site.py': 'x'}),
        'k-venv2': ('venv', {'pyvenv.cfg': 'home = /usr'}),
        'k-tag': ('build-cache', {'CACHEDIR.TAG': TAG, 'blob': 'x'}),
    }

    def test_each_allowlisted_kind_is_removable_only_with_the_flag(self):
        for name, (cache, files) in self.KINDS.items():
            self.cached_worktree(name, cache, files)
        plain = self.scan()
        plain_plan = self.plan
        for name in self.KINDS:
            self.assertEqual(plain[name]['group'], 'decide', name)
            self.assertIn('ignored', self.codes(plain[name]))
        time.sleep(1.1)
        rows = self.scan('--allow-caches')
        for name in self.KINDS:
            self.assertEqual(rows[name]['group'], 'done', (name, rows[name]['why']))
            self.assertIn('Rebuildable caches', rows[name]['why'])
        self.assertTrue(self.report['settings']['allow_caches'])
        self.assertEqual(self.report['caches']['folders'], len(self.KINDS))
        page = self.plan.with_name(self.plan.name.replace('scan-', 'report-').replace('.json', '.html')).read_text()
        self.assertIn('Caches treated as rebuildable', page)
        self.assertIn('node_modules', page)
        # A plan scanned without the flag cannot be used with it.
        res = self.remove(plain['k-node']['id'], plan=plain_plan, extra=('--allow-caches',))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('scan --allow-caches again', res.stderr)
        self.assertTrue((self.repo / '.claude/worktrees/k-node').exists())
        # Without the flag at removal, caches still block.
        res = self.remove(rows['k-node']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        res = self.remove(rows['k-node']['id'], extra=('--allow-caches',))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse((self.repo / '.claude/worktrees/k-node').exists())
        receipt = json.loads(sorted(self.out.glob('remove-receipt-*.json'), key=os.path.getmtime)[-1].read_text())
        self.assertTrue(receipt['allow_caches'])

    def test_non_cache_files_beside_or_inside_caches_still_block(self):
        self.cached_worktree('in-env', 'node_modules', {'pkg/index.js': 'x', '.env': 'TOKEN=1'})
        self.cached_worktree('in-db', '.pytest_cache', {'valuable.db': 'precious'})
        wt = self.cached_worktree('beside', 'node_modules', {'pkg/index.js': 'x'}, age=False)
        (wt / 'valuable.db').write_text('precious')
        (wt / '.env').write_text('TOKEN=1')
        self.age(wt)
        self.cached_worktree('fake-venv', '.venv', {'lib/data.txt': 'x'})
        rows = self.scan('--allow-caches')
        for name in ('in-env', 'in-db', 'beside', 'fake-venv'):
            self.assertEqual(rows[name]['group'], 'decide', (name, rows[name]['why']))
            self.assertIn('ignored', self.codes(rows[name]))
        self.assertIn('.env', rows['in-env']['why'])
        self.assertIn('valuable.db', rows['beside']['why'])
        res = self.remove(rows['in-db']['id'], extra=('--allow-caches',))
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertEqual((self.repo / '.claude/worktrees/in-db/.pytest_cache/valuable.db').read_text(), 'precious')

    def test_symlink_out_of_the_copy_and_tracked_cache_block(self):
        wt = self.cached_worktree('linky', 'node_modules', {'pkg/index.js': 'x'}, age=False)
        os.symlink(self.base, wt / 'node_modules' / 'escape')
        self.age(wt)
        inner = self.cached_worktree('inner-link', 'node_modules', {'pkg/index.js': 'x'}, age=False)
        os.symlink(inner / 'a.txt', inner / 'node_modules' / 'ok-link')
        self.age(inner)
        tracked = self.worktree('tracked', age=False)
        (tracked / 'node_modules').mkdir()
        (tracked / 'node_modules' / 'vendored.js').write_text('x')
        git(tracked, 'add', '-f', 'node_modules/vendored.js')
        git(tracked, 'commit', '-m', 'vendor')
        git(tracked, 'push', '-u', 'origin', 'tracked')
        (tracked / 'node_modules' / 'extra.js').write_text('y')
        self.age(tracked)
        venv = self.cached_worktree('venv-link', '.venv', {'pyvenv.cfg': 'home = /usr'}, age=False)
        (venv / '.venv' / 'bin').mkdir()
        os.symlink(sys.executable, venv / '.venv' / 'bin' / 'python3')
        self.age(venv)
        badvenv = self.cached_worktree('venv-badlink', '.venv', {'pyvenv.cfg': 'home = /usr'}, age=False)
        (badvenv / '.venv' / 'lib').mkdir()
        os.symlink(self.base, badvenv / '.venv' / 'lib' / 'python3')
        self.age(badvenv)
        rows = self.scan('--allow-caches')
        self.assertEqual(rows['venv-link']['group'], 'done', rows['venv-link']['why'])
        self.assertEqual(rows['venv-badlink']['group'], 'decide', rows['venv-badlink']['why'])
        self.assertEqual(rows['linky']['group'], 'decide', rows['linky']['why'])
        self.assertIn('points outside', rows['linky']['why'])
        self.assertEqual(rows['inner-link']['group'], 'done', rows['inner-link']['why'])
        self.assertEqual(rows['tracked']['group'], 'decide', rows['tracked']['why'])
        self.assertIn('tracked', rows['tracked']['why'])

class CacheBypassTest(Base):

    def setUp(self):
        super().setUp()
        (self.repo / '.git' / 'info' / 'exclude').write_text('node_modules/\n.mypy_cache/\n')

    def cache_wt(self, name, cache, files):
        wt = self.worktree(name, age=False)
        for rel, text in files.items():
            p = wt / cache / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return wt

    def test_env_symlink_to_inner_file_blocks(self):
        wt = self.cache_wt('envlink', 'node_modules', {'credentials': 'TOKEN=secret', 'pkg/i.js': 'x'})
        os.symlink('credentials', wt / 'node_modules' / '.env')
        self.age(wt)
        row = self.scan('--allow-caches')['envlink']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('.env', row['why'])

    def test_unproven_cache_db_blocks(self):
        wt = self.cache_wt('mypydb', '.mypy_cache', {'3.11/cache.db': 'whatever', '3.11/m.json': '{}'})
        self.age(wt)
        row = self.scan('--allow-caches')['mypydb']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_venv_interpreter_link_must_be_an_executable_file(self):
        (self.repo / '.git' / 'info' / 'exclude').write_text('.venv/\n')
        wt = self.cache_wt('venvdir', '.venv', {'pyvenv.cfg': 'home = /usr'})
        (wt / '.venv' / 'bin').mkdir()
        os.symlink(self.base, wt / '.venv' / 'bin' / 'python3')
        self.age(wt)
        row = self.scan('--allow-caches')['venvdir']
        self.assertEqual(row['group'], 'decide', row['why'])

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root can read any folder')
    def test_unreadable_cache_blocks(self):
        wt = self.cache_wt('lockedcache', 'node_modules', {'pkg/i.js': 'x', 'sealed/x.js': 'x'})
        os.chmod(wt / 'node_modules' / 'sealed', 0)
        self.addCleanup(os.chmod, wt / 'node_modules' / 'sealed', 0o700)
        self.age(wt)
        row = self.scan('--allow-caches')['lockedcache']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_tracked_path_containment_ignores_letter_case(self):
        wt = self.cache_wt('casey', 'node_modules', {'pkg/i.js': 'x'})
        blocking, caches = acs.split_caches(str(wt), ['node_modules/'], ['Node_Modules/vendored.js'], acs.Budget(30))
        self.assertEqual(caches, [])
        self.assertTrue(blocking and 'tracked' in blocking[0], blocking)


class RaceTest(Base):

    def test_file_written_after_live_check_refuses_removal(self):
        wt = self.worktree('racy')
        (self.repo / '.git' / 'info' / 'exclude').write_text('late.env\n')
        row = self.scan()['racy']
        self.assertEqual(row['group'], 'done', row['why'])

        def write_late(step, _row):
            if step == 'live':
                (wt / 'late.env').write_text('TOKEN=new')
        with mock.patch.object(acs, '_after_slow_step', write_late):
            rc, out = self.remove_inprocess(row['id'])
        self.assertEqual(rc, 1, out)
        self.assertIn('final check', out)
        self.assertEqual((wt / 'late.env').read_text(), 'TOKEN=new')

class RefsAndDependenciesTest(Base):

    def test_annotated_tag_only_commit_blocks(self):
        clone = self.clone(self.tmproot / 'jt', 'tagged', age=False)
        self.commit(clone, 't.txt', 'kept only by a tag', 'tagged work')
        git(clone, 'tag', '-a', 'v-local', '-m', 'local only')
        git(clone, 'reset', '--hard', 'origin/main')
        git(clone, 'reflog', 'expire', '--expire=now', '--all')
        self.age(clone)
        row = self.scan()['tagged']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('private-history', self.codes(row))

    def test_alternates_lender_and_borrower_are_protected(self):
        lender = self.clone(self.tmproot / 'ja', 'lender')
        (self.tmproot / 'jb').mkdir()
        git(self.tmproot / 'jb', 'clone', '--shared', str(lender), 'borrower')
        self.age(self.tmproot / 'jb' / 'borrower')
        rows = self.scan()
        self.assertIn('dependents', self.codes(rows['lender']), rows['lender']['why'])
        self.assertIn('unsupported', self.codes(rows['borrower']), rows['borrower']['why'])
        res = self.remove(rows['lender']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue((lender / '.git').is_dir())

    def _borrower_with_alternates(self, mode):
        lender = self.clone(self.tmproot / 'ja', 'lender')
        (self.tmproot / 'jb').mkdir()
        git(self.tmproot / 'jb', 'clone', '--shared', str(lender), 'borrower')
        borrower = self.tmproot / 'jb' / 'borrower'
        self.age(borrower)
        alt = borrower / '.git' / 'objects' / 'info' / 'alternates'
        if mode == 'symlink':
            target = self.base / 'alternates-target'
            target.write_text(alt.read_text())
            alt.unlink()
            alt.symlink_to(target)
        else:
            alt.chmod(0)
            self.addCleanup(alt.chmod, 0o644)
        rows = self.scan()
        self.assertIn('unknown', self.codes(rows['lender']), rows['lender']['why'])
        self.assertNotEqual(rows['lender']['group'], 'done')
        res = self.remove(rows['lender']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue((lender / '.git').is_dir())

    def test_lender_blocks_when_discovered_borrower_alternates_is_a_symlink(self):
        self._borrower_with_alternates('symlink')

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads mode-000 files')
    def test_lender_blocks_when_discovered_borrower_alternates_is_unreadable(self):
        self._borrower_with_alternates('unreadable')

    def test_worktree_commit_kept_only_by_orig_head_blocks(self):
        wt = self.worktree('orighead', detach='HEAD', age=False)
        base = head(wt)
        self.commit(wt, 'o.txt', 'kept only by ORIG_HEAD', 'O')
        lost = head(wt)
        git(wt, 'reset', '--hard', base)
        gitdir = Path(git(wt, 'rev-parse', '--absolute-git-dir').stdout.strip())
        self.assertEqual((gitdir / 'ORIG_HEAD').read_text().strip(), lost)
        (gitdir / 'logs' / 'HEAD').write_text('')  # its reflog has expired
        self.age(wt)
        row = self.scan()['orighead']
        self.assertIn('private-history', self.codes(row), row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(wt.exists())

    def test_clone_commit_kept_only_by_orig_head_blocks(self):
        clone = self.clone(self.tmproot / 'jo', 'origclone', age=False)
        self.commit(clone, 'o.txt', 'kept only by ORIG_HEAD', 'O')
        git(clone, 'reset', '--hard', 'origin/main')
        for p in (clone / '.git' / 'logs').rglob('*'):
            if p.is_file():
                p.write_text('')
        self.age(clone)
        row = self.scan()['origclone']
        self.assertIn('private-history', self.codes(row), row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(clone.exists())

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads mode-000 folders')
    def test_unreadable_reflog_folder_blocks(self):
        clone = self.clone(self.tmproot / 'jr', 'unread', age=False)
        self.commit(clone, 'r.txt', 'kept only by a branch reflog', 'R')
        git(clone, 'reset', '--hard', 'origin/main')
        (clone / '.git' / 'logs' / 'HEAD').write_text('')
        (clone / '.git' / 'ORIG_HEAD').unlink()
        self.age(clone)
        hidden = clone / '.git' / 'logs' / 'refs' / 'heads'
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o755)
        row = self.scan()['unread']
        self.assertIn('unknown', self.codes(row), row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(clone.exists())

    def test_explicit_root_source_in_temp_folder_is_protected(self):
        src = self.clone(self.tmproot / 'src', 'proj')
        rows = self.scan('--root', str(self.tmproot / 'src'))
        self.assertIn('protected-main', self.codes(rows['proj']), rows['proj']['why'])
        res = self.remove(rows['proj']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(src.exists())

    def test_private_reflog_covered_only_by_stale_remote_ref_is_checked_live(self):
        wt = self.worktree('reflogged', detach='HEAD', age=False)
        base = head(wt)
        self.commit(wt, 'r.txt', 'only in the reflog', 'R')
        git(wt, 'push', 'origin', 'HEAD:refs/heads/side')
        git(wt, 'fetch', 'origin')
        git(wt, 'checkout', '--detach', base)
        git(self.remote, 'update-ref', '-d', 'refs/heads/side')
        self.age(wt)
        row = self.scan()['reflogged']
        self.assertEqual(row['group'], 'done', row['why'])  # cached evidence says fine
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('not on the remote', res.stdout)
        self.assertTrue(wt.exists())


class GitHelperTest(Base):

    def fake_bin(self, name, marker):
        bindir = self.base / 'bin'
        bindir.mkdir(exist_ok=True)
        p = bindir / name
        p.write_text(f'#!/bin/sh\necho ran >> "{marker}"\nexit 1\n')
        p.chmod(0o755)
        env = dict(self.env, PATH=f"{bindir}{os.pathsep}{self.env['PATH']}")
        return env

    def test_unknown_transport_helper_is_never_run(self):
        marker = self.base / 'helper-ran'
        env = self.fake_bin('git-remote-acstest', marker)
        wt = self.worktree('helper')
        git(self.repo, 'remote', 'add', 'aaa', 'acstest::anything')
        row = self.scan()['helper']
        res = subprocess.run([sys.executable, str(SCRIPT), 'remove', '--plan', str(self.plan), '--ids', row['id'],  # ubs:ignore
                              '--confirm', '--no-github', '--trash-dir', str(self.trash), '--temp-root', str(self.tmproot),
                              *sum((['--accept-unreadable', n] for n in self.accept), [])],
                             capture_output=True, text=True, env=env, timeout=300)  # ubs:ignore -- argv list
        self.assertFalse(marker.exists(), res.stdout + res.stderr)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(wt.exists())

    def test_partial_clone_is_refused_without_fetching(self):
        git(self.remote, 'config', 'uploadpack.allowfilter', 'true')
        (self.tmproot / 'jp').mkdir()
        git(self.tmproot / 'jp', 'clone', '--filter=blob:none', '--no-checkout', f'file://{self.remote}', 'partial')
        clone = self.tmproot / 'jp' / 'partial'
        marker = self.base / 'ssh-ran'
        env = self.fake_bin('ssh', marker)
        git(clone, 'remote', 'set-url', 'origin', 'ssh://example.invalid/x.git')
        self.age(clone)
        res = subprocess.run([sys.executable, str(SCRIPT), 'scan', '--home', str(self.home), '--temp-root',  # ubs:ignore
                              str(self.tmproot), '--out', str(self.out), '--no-github', '--time-limit', '120',
                              *sum((['--accept-unreadable', n] for n in self.accept), [])],
                             capture_output=True, text=True, env=env, timeout=300)  # ubs:ignore -- argv list
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = {Path(r['path']).name: r for r in json.loads(self.latest_plan().read_text())['copies']}
        self.assertIn('unsupported', self.codes(rows['partial']), rows['partial']['why'])
        self.assertFalse(marker.exists())


class SafeIOTest(Base):

    def test_symlinked_plan_is_refused(self):
        wt = self.worktree('plan-link')
        row = self.scan()['plan-link']
        link = self.out / 'linked-plan.json'
        os.symlink(self.plan, link)
        res = self.remove(row['id'], plan=link)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertTrue(wt.exists())

    def test_replaced_git_folder_at_same_path_is_refused(self):
        clone = self.clone(self.tmproot / 'jg', 'regit')
        row = self.scan()['regit']
        os.rename(clone / '.git', self.base / 'old-git')
        subprocess.run(['cp', '-R', str(self.base / 'old-git'), str(clone / '.git')], check=True)  # ubs:ignore -- argv list, no shell
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('replaced', res.stdout)
        self.assertTrue(clone.exists())

class NumberValidationTest(Base):

    def test_non_finite_and_negative_numbers_are_rejected(self):
        self.worktree('nums')
        self.scan()
        for flag, value in (('--time-limit', 'nan'), ('--time-limit', 'inf'), ('--time-limit', '-1'),
                            ('--time-limit', '0')):
            res = self.cli('remove', '--plan', str(self.plan), '--ids', 'x', flag, value)
            self.assertEqual(res.returncode, 2, (flag, value, res.stderr))
        for flag, value in (('--time-limit', 'nan'), ('--recent-days', '-2'), ('--recent-days', 'inf')):
            res = self.cli('scan', extra=(flag, value))
            self.assertEqual(res.returncode, 2, (flag, value, res.stderr))


class WordingTest(Base):
    """Help and page say what really happens."""

    def test_help_states_quiescence_and_best_effort_budget(self):
        res = self.run_tool('remove', '--help')
        text = ' '.join(res.stdout.split())
        self.assertIn('nothing writes into a copy', text)
        res = self.run_tool('scan', '--help')
        text = ' '.join(res.stdout.split())
        self.assertIn('No working copy is changed', text)
        self.assertIn('best-effort', text)
        self.assertNotIn('real overall budget', SCRIPT.read_text())


# ------------------------------------------------------------ the report page

DEMO = Path(__file__).parents[1] / 'demo' / 'render_demo.py'
_dspec = importlib.util.spec_from_file_location('render_demo', DEMO)
render_demo = importlib.util.module_from_spec(_dspec)
_dspec.loader.exec_module(render_demo)

# Anything that could make a browser ask another machine for something.
NETWORK_MARKS = ('http://', 'https://', 'ftp://', 'ws://', 'wss://', '//www', 'data:', 'blob:', 'src=', 'srcset', 'url(', '@import',
                 '@font-face', '<link', '<img', '<image', '<iframe', '<frame', '<object', '<embed', '<video',
                 '<audio', '<source', '<track', '<form', '<base', 'action=', 'ping=', 'xlink', 'fetch(', 'XMLHttp',
                 'WebSocket', 'EventSource', 'sendBeacon', 'importScripts', 'import(', 'Worker(',
                 'navigator.', 'location', 'document.cookie', 'window.open', 'http-equiv')


def page_data(page, name):
    """The JSON a page embeds as `const NAME=...;`, exactly as a browser would read it."""
    raw = page.split(f'const {name}=', 1)[1].split(';\n', 1)[0]
    return raw, json.loads(raw)


def assert_no_network(case, page):
    for mark in NETWORK_MARKS:
        case.assertNotIn(mark, page, f'the page must not reference {mark!r}')
    case.assertEqual(page.count('<script'), 1, 'one inline script, nothing else')
    case.assertEqual(page.count('</script>'), 1)
    case.assertNotIn('<script ', page, 'the script tag carries no src or other attribute')
    for target in re.findall(r'href\s*[=:]\s*["\']?([^"\'\s>+]*)', page):
        case.assertTrue(target in ('', '#') or target.startswith('#'), f'only in-page links are allowed: {target!r}')
    case.assertIn('<meta name="referrer" content="no-referrer">', page)


class DemoPageTest(unittest.TestCase):
    """The synthetic demo runs through the same render_html() a real scan uses."""

    def setUp(self):
        self.report, self.history = render_demo.build(acs)
        self.page = acs.render_html(self.report, history=self.history)
        self.share = acs.render_html(self.report, redact=True, history=self.history)

    def test_demo_pages_make_no_network_references(self):
        assert_no_network(self, self.page)
        assert_no_network(self, self.share)

    def test_demo_page_says_what_can_go_and_that_sizes_are_not_exact(self):
        self.assertIn('<h1>16 finished copies can come off this disk</h1>', self.page)
        self.assertIn('<small>up to</small>9.6 GB', self.page)
        self.assertIn('not exact reclaimable bytes', self.page)
        self.assertIn('How sure these numbers are', self.page)
        self.assertIn('Private to this computer', self.page)

    def test_page_supports_both_themes_keyboard_focus_and_reduced_motion(self):
        for needle in ('prefers-color-scheme:dark', ':root[data-theme="dark"]', ':root:not([data-theme="light"])',
                       ':focus-visible', 'prefers-reduced-motion:reduce', 'width=device-width',
                       'env(safe-area-inset-left', 'system-ui'):
            self.assertIn(needle, self.page, needle)
        # Every chart has a table twin and the detail layer answers to keys as well as the pointer.
        for chart in ('time-tv', 'why-tv', 'proj-tv', 'age-tv'):
            self.assertIn(f'<details class="tv" id="{chart}">', self.page)
        self.assertIn('ArrowRight', self.page)

    def test_demo_history_reaches_the_private_page_only(self):
        _, meta = page_data(self.page, 'META')
        self.assertEqual(meta['histState'], 'on')
        self.assertEqual(len(meta['hist']), 13)
        self.assertEqual(set(meta['hist'][0]), {'t', 'free', 'mb', 'n', 'partial'})
        raw, shared = page_data(self.share, 'META')
        self.assertEqual((shared['histState'], shared['hist'], shared['histCount']), ('hidden', [], 13))
        for point in self.history[:-1]:
            self.assertNotIn(str(point['t']), self.share)
        self.assertNotIn(self.history[0]['scope'], self.page + self.share)

    def test_history_from_other_settings_is_not_drawn(self):
        other = [dict(p, scope='0' * 12) for p in self.history]
        _, meta = page_data(acs.render_html(self.report, history=other), 'META')
        self.assertEqual((meta['histState'], meta['hist'], meta['histCount']), ('on', [], 0))
        _, off = page_data(acs.render_html(self.report), 'META')
        self.assertEqual(off['histState'], 'off')

    def test_shareable_demo_page_has_no_demo_names_anywhere(self):
        seeds = {'/Users/sam', 'sam/'}
        for c in self.report['copies']:
            seeds.update({c['name'], c['id'], c['project'], c['path']})
            if c['chat']:
                seeds.add(c['chat'].split(': ', 1)[-1])
        for seed in sorted(s for s in seeds if len(s) > 4):
            self.assertNotIn(seed, self.share, seed)
        raw, rows = page_data(self.share, 'ROWS')
        self.assertEqual({r['name'] for r in rows}, {f'copy {n}' for n in range(1, len(rows) + 1)})
        self.assertTrue(all(re.fullmatch(r'project \d+', r['project']) for r in rows))
        self.assertTrue(all(r['id'] == '' and r['path'] == '' and r['chat'] is None for r in rows))

    def test_script_data_cannot_close_or_open_a_tag(self):
        bad = 'x</script><script>alert(1)</script><!-- ]]> \u2028 \u2029 <img src=x onerror=alert(1)>'
        report = json.loads(json.dumps(self.report))
        for c in report['copies']:
            c.update(name=bad, why=bad, chat=bad, project=bad, path='/tmp/' + bad, kind=bad)
        report['warnings'] = [bad]
        report['stores'] = [{'name': bad, 'path': bad, 'state': bad, 'detail': bad}]
        report['leftovers']['non_git'] = ['/tmp/' + bad]
        report['generated_at'] = bad
        report['changed_note'] = bad
        for redact in (False, True):
            page = acs.render_html(report, redact=redact, history=self.history)
            self.assertEqual(page.count('<script'), 1)
            self.assertEqual(page.count('</script>'), 1)
            self.assertNotIn('<img', page)
            self.assertNotIn('<!--', page)
            for name in ('ROWS', 'META'):
                raw, _ = page_data(page, name)
                self.assertNotIn('<', raw)
                self.assertNotIn('\u2028', raw)
                self.assertNotIn('\u2029', raw)
        raw, rows = page_data(acs.render_html(report, history=self.history), 'ROWS')
        self.assertIn('\\u003c/script>', raw)
        self.assertEqual(rows[0]['name'], bad, 'the data still round-trips exactly')

    def test_edge_case_reports_render(self):
        empty = dict(self.report, copies=[])
        self.assertIn('No agent copies were found', acs.render_html(empty, history=None))
        none_done = dict(self.report, copies=[c for c in self.report['copies'] if c['group'] != 'done'])
        self.assertIn('No copy is ready to remove yet', acs.render_html(none_done, history=self.history))
        unmeasured = dict(self.report, copies=[dict(c, size_mb=None) for c in self.report['copies']], disk={})
        page = acs.render_html(unmeasured, history=self.history[-1:])
        self.assertIn('No copy had its size measured', page)
        self.assertNotIn('class="fig"', page)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_page_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            for n, page in enumerate((self.page, self.share)):
                js = Path(d) / f'page{n}.js'
                js.write_text(page.split('<script>', 1)[1].rsplit('</script>', 1)[0])
                res = subprocess.run(['node', '--check', str(js)], capture_output=True, text=True)  # ubs:ignore -- argv list
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_hosted_live_demo_is_the_tools_page_plus_one_strip(self):
        site = Path(__file__).parents[1] / 'docs' / 'index.html'
        hosted = site.read_text()
        self.assertEqual(hosted, render_demo.site_page(acs, self.report, self.history),
                         'docs/index.html is stale: run python3 demo/render_demo.py --site')
        bare = hosted.replace(render_demo.SITE_CARD, '').replace(render_demo.SITE_STYLE, '')
        self.assertEqual(bare.replace(render_demo.SITE_STRIP, ''), self.page)
        # The only outside addresses on the hosted page are its own, its card picture and the repository.
        allowed = {render_demo.SITE_URL, render_demo.SITE_URL + 'card.png', render_demo.REPO_URL}
        self.assertEqual(set(re.findall(r'https://[^"\s<]+', hosted)), allowed)
        self.assertEqual(hosted.count('http://'), 0)
        self.assertIn(f'<a href="{render_demo.REPO_URL}">', hosted)
        # None of them is something the page loads: one link, and tags only a link-card builder reads.
        assert_no_network(self, bare.replace(render_demo.SITE_STRIP, ''))
        self.assertTrue((site.parent / '.nojekyll').exists(), 'GitHub Pages must serve the file as it is')

    def test_hosted_demo_gives_a_link_card_a_title_and_a_picture(self):
        docs = Path(__file__).parents[1] / 'docs'
        head = (docs / 'index.html').read_text().split('</head>', 1)[0]
        for tag in ('og:title', 'og:description', 'og:image', 'og:url'):
            self.assertEqual(head.count(f'<meta property="{tag}" content="'), 1, tag)
        self.assertIn('<meta name="twitter:card" content="summary_large_image">', head)
        self.assertIn(f'content="{render_demo.SITE_URL}card.png"', head)
        self.assertIn('Invented demo data', render_demo.SITE_ABOUT)
        card = (docs / 'card.png').read_bytes()
        self.assertEqual(card[:8], b'\x89PNG\r\n\x1a\n')
        width, height = int.from_bytes(card[16:20], 'big'), int.from_bytes(card[20:24], 'big')
        self.assertEqual((width, height), (1280, 640), 'the size link cards expect')
        self.assertLess(len(card), 1_000_000)

    def test_background_is_drawn_with_gradients_only_in_both_themes(self):
        for page in (self.page, self.share):
            style = page.split('<style>', 1)[1].split('</style>', 1)[0]
            self.assertIn('body::before', style)
            self.assertIn('radial-gradient(var(--dot) 1px', style)
            # Light value once, dark value under the system setting and again under the explicit dark theme.
            for token in ('--glow:', '--glow2:', '--dot:'):
                self.assertEqual(style.count(token), 3, token)
            # No picture behind it: nothing to fetch and nothing embedded.
            for mark in ('url(', 'data:', '<img', 'image-set('):
                self.assertNotIn(mark, page)
            # The pattern can never catch a click or sit above the content.
            self.assertIn('pointer-events:none;z-index:0', style)
            self.assertIn('position:relative;z-index:1}', style)

    def pure_helpers(self, expression):
        """Run the page script's own pure helpers (sizes, changes, strip labels) in node; return the result."""
        js = self.page.split('<script>', 1)[1].rsplit('</script>', 1)[0]
        pure = js.split('/* pure:start', 1)[1].split('*/', 1)[1].split('/* pure:end */', 1)[0]
        self.assertNotIn('document', pure)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'pure.js'
            f.write_text(pure + '\nconsole.log(JSON.stringify(' + expression + '));\n')
            res = subprocess.run(['node', str(f)], capture_output=True, text=True)  # ubs:ignore -- argv list
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_a_size_and_its_change_share_a_unit(self):
        got = self.pure_helpers('[gb(1021), gb(999), gb(1000), gb(3121), chg(1021, 3121), chg(-586, 4400), '
                                'chg(2253, 7435), chg(30, 4400), chg(200, 800), chg(1500, 900), chg(0.4, 5000), '
                                'gbLike(800, 27000), gbLike(40, 27000)]')
        self.assertEqual(got, ['1.0 GB', '999 MB', '1.0 GB', '3.0 GB', '+1.0 GB', '\u22120.6 GB', '+2.2 GB', '+30 MB',
                               '+200 MB', '+1.5 GB', '', '0.8 GB', '40 MB'])
        # The header that used to read "3.0 GB (+1021 MB)": every change of 1,000 MB or more is in GB,
        # and beside a total in GB a change of 100 MB or more is in GB too.
        sweep = self.pure_helpers('[900, 990, 1000, 1021, 1023, 1024, 1500, 9999].map(d => [chg(d, 3000), chg(-d, 500), gb(d)])')
        for up, down, size in sweep:
            for text in (up, down, size):
                self.assertNotRegex(text, r'\d{4,} MB', text)
            self.assertTrue(up.endswith(' GB'), up)
        self.assertEqual([acs._fmt_mb(v) for v in (999, 1000, 1021, 3121)], ['999 MB', '1.0 GB', '1.0 GB', '3.0 GB'])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_every_group_in_the_strip_keeps_a_label_at_any_width(self):
        # Label widths as a 14.5px system font draws them: [group, full label, short label].
        labels = [['inuse', 95, 46], ['recent', 100, 52], ['decide', 112, 64], ['done', 110, 62]]
        demo = [3121, 7435, 6921, 9827]          # the demo's four groups, in MB
        tiny = [30, 7435, 6921, 9827]            # one group far too small to carry any label
        cases = [(name, width, sizes) for name, sizes in (('demo', demo), ('tiny', tiny))
                 for width in (343, 368, 600, 1048)]   # 343 px is the strip on a 375 px phone
        runs = [[{'k': k, 'w': mb / sum(sizes) * width, 'full': full, 'short': short}
                 for (k, full, short), mb in zip(labels, sizes)] for _, width, sizes in cases]
        plans = self.pure_helpers(json.dumps(runs) + '.map(labelPlan)')
        modes = {}
        for (name, width, _), plan in zip(cases, plans):
            self.assertEqual([x['k'] for x in plan['labels']], [k for k, _, _ in labels], (name, width, 'a group lost its label'))
            modes[name, width] = plan['mode']
            if plan['mode'] == 'list':
                self.assertTrue(all(x['form'] == 'full' for x in plan['labels']))
        self.assertEqual(modes['demo', 343], 'list', 'on a phone the labels move to the keyed list')
        self.assertEqual(modes['demo', 1048], 'direct')
        self.assertEqual(modes['tiny', 1048], 'list', 'one group too small for a label moves them all to the list')
        # The page carries the list styling and never removes a strip label outright.
        self.assertIn('.runlist{', self.page)
        self.assertIn('labelPlan(runs)', self.page)
        self.assertNotIn('sp.remove()', self.page)

    def test_demo_script_writes_both_pages(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / 'demo.html'
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(render_demo.main(['--out', str(out), '--redact']), 0)
            self.assertEqual(out.read_text(), self.page)
            self.assertEqual((Path(d) / 'demo-shareable.html').read_text(), self.share)


class ScanHistoryTest(Base):
    def state(self):
        return self.home / '.local' / 'state' / 'agent-copy-sort'

    def history_file(self):
        return self.state() / 'history.json'

    def test_scan_history_is_private_numbers_only_and_reaches_the_page(self):
        wt = self.worktree('histsecret-wt')
        self.owner(wt, days_ago=9, title='HIST-SECRET-TITLE')
        self.scan()
        self.scan()
        self.assertEqual(stat.S_IMODE(os.stat(self.state()).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.history_file()).st_mode), 0o600)
        text = self.history_file().read_text()
        for seed in ('histsecret-wt', 'HIST-SECRET-TITLE', str(self.base), 'proj', 'main'):
            self.assertNotIn(seed, text, seed)
        data = json.loads(text)
        self.assertEqual(len(data['points']), 2)
        for p in data['points']:
            self.assertEqual(set(p), {'t', 'scope', 'free', 'total', 'snaps', 'n', 'mb', 'partial'})
            self.assertRegex(p['scope'], r'^[0-9a-f]{12}$')
            flat = [p['t'], p['free'], p['total'], p['partial'], *p['n'], *p['mb']]
            self.assertTrue(all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in flat), p)
            self.assertGreaterEqual(sum(p['n']), 1)
        pages = sorted(self.out.glob('report-*.html'), key=os.path.getmtime)
        _, meta = page_data(pages[-1].read_text(), 'META')
        self.assertEqual((meta['histState'], len(meta['hist'])), ('on', 2))
        assert_no_network(self, pages[-1].read_text())
        # The plan a later `remove` reads is unchanged by the history: it carries none of it.
        self.assertNotIn('history', json.loads(self.latest_plan().read_text()))

    def test_no_history_flag_reads_and_writes_nothing(self):
        self.worktree('nohist')
        self.scan('--no-history')
        self.assertFalse(self.history_file().exists())
        _, meta = page_data(next(self.out.glob('report-*.html')).read_text(), 'META')
        self.assertEqual((meta['histState'], meta['hist']), ('off', []))

    def test_shareable_scan_page_carries_no_private_strings_in_chart_data(self):
        other = self.home / 'Desktop' / 'secretproject-qqq'
        other.mkdir(parents=True)
        git(other, 'init')
        (other / 'a.txt').write_text('a')
        git(other, 'add', '.')
        git(other, 'commit', '-m', 'first')
        path = other / '.claude' / 'worktrees' / 'secretbranch-zzz'
        git(other, 'worktree', 'add', '-b', 'secretbranch-zzz', str(path))
        (path / 'secretfile-kkk.txt').write_text('x')
        self.age(path)
        wt = self.worktree('secretname-xyz')
        (wt / 'secretfile-abc.txt').write_text('x')
        self.age(wt)
        self.owner(wt, days_ago=9, title='SECRET-TITLE-123')
        self.scan()
        rows = self.scan('--redact')
        share = sorted(self.out.glob('report-*-shareable.html'), key=os.path.getmtime)[-1].read_text()
        points = json.loads(self.history_file().read_text())['points']
        seeds = ['secretproject-qqq', 'secretbranch-zzz', 'secretfile-kkk', 'secretname-xyz', 'secretfile-abc',
                 'SECRET-TITLE-123', str(self.base), str(self.home), 'Desktop', points[0]['scope'], str(points[0]['t']),
                 *[r['id'] for r in rows.values()]]
        for seed in seeds:
            self.assertNotIn(seed, share, seed)
        assert_no_network(self, share)
        _, shown = page_data(share, 'ROWS')
        self.assertEqual(len(shown), len(rows))
        for r in shown:
            self.assertEqual(set(r), {'g', 'tool', 'mb', 'touch', 'codes', 'id', 'name', 'why', 'chat', 'path', 'project'})
            self.assertRegex(r['name'], r'^copy \d+$')
            self.assertRegex(r['project'], r'^project \d+$')
            self.assertEqual((r['id'], r['path'], r['chat']), ('', '', None))
            self.assertTrue(set(r['codes']) <= set(acs.REDACTED_TEXT))
            self.assertIn(r['tool'], ('Claude Code', 'Codex', 'Cursor', 'Temp folder', 'Other worktree'))
        _, meta = page_data(share, 'META')
        self.assertEqual((meta['histState'], meta['hist'], meta['histCount']), ('hidden', [], 2))
        self.assertEqual(set(meta), {'groups', 'disk', 'reasons', 'redact', 'histState', 'histCount', 'hist'})

    def test_history_is_bounded_and_keeps_the_newest(self):
        report, _ = render_demo.build(acs)
        state = self.base / 'state'
        now = time.time()
        with mock.patch.object(acs, 'HISTORY_MAX_POINTS', 5):
            for n in range(12):
                kept = acs.record_history(state, report, now - (12 - n) * 3600)
        self.assertEqual(len(kept), 5)
        self.assertEqual([p['t'] for p in kept], [int(now - k * 3600) for k in (5, 4, 3, 2, 1)])
        self.assertEqual(len(json.loads((state / 'history.json').read_text())['points']), 5)
        self.assertLess((state / 'history.json').stat().st_size, 4096)
        # At the real cap the file stays far below the byte limit it is read with.
        full = [dict(kept[0], t=kept[0]['t'] - k) for k in range(acs.HISTORY_MAX_POINTS)]
        size = len(json.dumps({'tool': acs.TOOL, 'version': 1, 'points': full}, separators=(',', ':')))
        self.assertLess(size, acs.HISTORY_MAX_BYTES // 2)

    def test_history_ignores_what_it_cannot_trust(self):
        report, _ = render_demo.build(acs)
        state = acs.ensure_private_dir(self.base / 'state')
        hist = state / 'history.json'
        now = time.time()
        good = acs.history_point(report, now - 60)
        junk = [dict(good, free='<script>'), dict(good, scope='../../etc'), dict(good, n=[1, 2]), dict(good, t=now + 9e6),
                dict(good, mb=[1, 2, 3, float('1e99')]), dict(good, t=True), 'text', None, dict(good, name='/Users/x')]
        hist.write_text(json.dumps({'tool': acs.TOOL, 'points': junk + [good]}))
        kept = acs.load_history(state, now)
        self.assertEqual(len(kept), 2, 'the good point and the one whose only fault was an extra key')
        self.assertTrue(all(set(p) == set(good) for p in kept), 'extra keys never come back')
        self.assertNotIn('/Users/x', json.dumps(kept))
        # Not ours, not JSON, or too big: treated as no history, then replaced on the next scan.
        for body in (json.dumps({'tool': 'other', 'points': [good]}), '{not json', 'x' * (acs.HISTORY_MAX_BYTES + 1)):
            hist.write_text(body)
            self.assertEqual(acs.load_history(state, now), [])
        self.assertEqual(len(acs.record_history(state, report, now)), 1)
        self.assertEqual(stat.S_IMODE(os.stat(hist).st_mode), 0o600)
        # A symlink is never read through or written through.
        victim = self.base / 'victim.json'
        victim.write_text(json.dumps({'tool': acs.TOOL, 'points': [good]}))
        hist.unlink()
        hist.symlink_to(victim)
        self.assertEqual(acs.load_history(state, now), [])
        self.assertEqual(len(acs.record_history(state, report, now)), 1)
        self.assertFalse(hist.is_symlink())
        self.assertEqual(json.loads(victim.read_text())['points'], [good])
        # A history folder other users could read is refused rather than used.
        loose = self.base / 'loose'
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        with self.assertRaises(acs.OutputError):
            acs.record_history(loose, report, now)

    def test_scan_still_succeeds_when_history_cannot_be_saved(self):
        self.worktree('nostate')
        self.state().parent.mkdir(parents=True)
        self.state().write_text('a file where the state folder should be')
        res = self.cli('scan')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('scan history was not saved', res.stderr)
        _, meta = page_data(next(self.out.glob('report-*.html')).read_text(), 'META')
        self.assertEqual(meta['histState'], 'off')


class BreakItLabTest(Base):
    """One test for each hole a break-it lab found by rigging throwaway copies with traps."""

    def setUp(self):
        super().setUp()
        (self.repo / '.git' / 'info' / 'exclude').write_text('node_modules/\n.venv/\nbuild/\n')

    def nested_repo(self, path, rel):
        sub = path / rel
        sub.mkdir(parents=True)
        git(sub, 'init')
        (sub / 'patch.js').write_text('// exists only here\n')
        git(sub, 'add', '.')
        git(sub, 'commit', '-m', 'local work')
        return sub / 'patch.js'

    def test_repository_inside_a_cache_folder_is_not_a_cache(self):
        node = self.worktree('k-node', age=False)
        (node / 'node_modules' / 'left-pad').mkdir(parents=True)
        (node / 'node_modules' / 'left-pad' / 'index.js').write_text('x')
        venv = self.worktree('k-venv', age=False)
        (venv / '.venv').mkdir()
        (venv / '.venv' / 'pyvenv.cfg').write_text('home = /usr')
        bare = self.worktree('k-bare', age=False)
        (bare / 'node_modules').mkdir()
        git(bare / 'node_modules', 'init', '--bare', 'kept.git')
        keep = [self.nested_repo(node, 'node_modules/mylib'), self.nested_repo(venv, '.venv/src/mylib'),
                bare / 'node_modules' / 'kept.git' / 'HEAD']
        for p in (node, venv, bare):
            self.age(p)
        rows = self.scan('--allow-caches')
        for name in ('k-node', 'k-venv', 'k-bare'):
            self.assertEqual(rows[name]['group'], 'decide', rows[name]['why'])
            self.assertIn('a git repository is inside it', rows[name]['why'])
            self.assertEqual(rows[name]['git']['caches'], [])
            res = self.remove(rows[name]['id'], extra=('--allow-caches',))
            self.assertEqual(res.returncode, 1, res.stdout)
        for p in keep:
            self.assertTrue(p.exists(), p)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root can list every folder')
    def test_folder_git_cannot_read_is_your_call(self):
        wt = self.worktree('unread-wt', age=False)
        clone = self.clone(self.tmproot / 'u', 'unread-clone', age=False)
        for p in (wt, clone):
            d = p / 'private-notes'
            d.mkdir()
            (d / 'plan.md').write_text('real work')
            os.chmod(d, 0)
            self.addCleanup(os.chmod, d, 0o700)
            self.age(p)
        rows = self.scan()
        for name in ('unread-wt', 'unread-clone'):
            self.assertEqual(rows[name]['group'], 'decide', rows[name]['why'])
            self.assertIn('unknown', self.codes(rows[name]))
            self.assertIn('git could not read part of this copy', rows[name]['why'])
            res = self.remove(rows[name]['id'])
            self.assertEqual(res.returncode, 1, res.stdout)
        for p in (wt, clone):
            os.chmod(p / 'private-notes', 0o700)
            self.assertEqual((p / 'private-notes' / 'plan.md').read_text(), 'real work')
            self.assertTrue((p / '.git').exists())  # not left half removed

    def test_chat_that_moved_into_a_copy_counts_for_that_copy(self):
        wt = self.worktree('moved')
        d = self.home / '.claude' / 'projects' / '-proj'
        d.mkdir(parents=True)
        lines = [json.dumps({'type': 'user', 'cwd': str(self.repo)})]
        lines += [json.dumps({'type': 'assistant', 'cwd': str(wt)})] * 3
        (d / 's1.jsonl').write_text('\n'.join(lines) + '\n')
        rows = self.scan()
        self.assertEqual(rows['moved']['group'], 'recent', rows['moved']['why'])
        res = self.remove(rows['moved']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertTrue(wt.exists())
        # An old chat cannot make a copy recent, so only its first folder is read.
        old = time.time() - 30 * 86400
        os.utime(d / 's1.jsonl', (old, old))
        self.assertEqual(self.scan()['moved']['group'], 'done')

    def forged_entry(self, path, kind):
        st, gst = os.lstat(path), os.lstat(path / '.git')
        ident = lambda s: {'dev': s.st_dev, 'ino': s.st_ino, 'dir': True, 'link': False}  # noqa: E731
        return {'id': acs.copy_id(str(path)), 'path': str(path), 'name': path.name, 'kind': kind, 'group': 'done',
                'identity': ident(st),
                'git': {'gitdir': str(path / '.git'), 'common': str(path / '.git'), 'head': head(path),
                        'gitdir_id': ident(gst), 'common_id': ident(gst)}}

    def write_plan(self, plan, name):
        path = self.out / name
        path.write_text(json.dumps(plan))
        os.chmod(path, 0o600)
        return path

    def test_plan_cannot_supply_settings_or_labels(self):
        self.worktree('okay')
        # Two originals, clean and pushed: one under a usual project folder, one somewhere else.
        desk = self.clone(self.home / 'Desktop', 'original')
        work = self.clone(self.home / 'work', 'elsewhere')
        self.scan()
        base = json.loads(self.plan.read_text())

        plan = json.loads(json.dumps(base))
        plan['copies'] += [self.forged_entry(desk, 'Claude Code'), self.forged_entry(work, 'Temp folder')]
        plan['settings']['temp_roots'].append(str(self.home / 'work'))
        plan['settings']['recent_days'] = 0
        labels = self.write_plan(plan, 'scan-forged-labels.json')
        for path, said in ((desk, 'the original'), (work, 'main checkout')):
            res = self.remove(acs.copy_id(str(path)), plan=labels)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn(said, res.stdout)
            self.assertTrue(path.exists())

        plan = json.loads(json.dumps(base))
        plan['copies'].append(self.forged_entry(desk, 'Claude Code'))
        (self.base / 'elsewhere').mkdir()
        plan['settings'].update(home=str(self.base / 'elsewhere'), roots=[])
        res = self.remove(acs.copy_id(str(desk)), plan=self.write_plan(plan, 'scan-forged-home.json'))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('different home folder', res.stderr)
        self.assertTrue(desk.exists())

    def test_removal_needs_the_scan_options_repeated(self):
        extra_tmp = self.base / 'more-tmp'
        clone = self.clone(extra_tmp, 'far')
        fresh = self.worktree('fresh', age=False)
        self.age(fresh, days=1)
        rows = self.scan('--temp-root', str(extra_tmp), '--recent-days', '0')
        self.assertEqual((rows['far']['group'], rows['fresh']['group']), ('done', 'done'))
        res = self.remove(rows['far']['id'], rows['fresh']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('give remove the same --temp-root', res.stdout)
        self.assertIn('Active recently', res.stdout)
        self.assertTrue(clone.exists() and fresh.exists())
        res = self.remove(rows['far']['id'], rows['fresh']['id'],
                          extra=('--temp-root', str(extra_tmp), '--recent-days', '0'))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(clone.exists() or fresh.exists())

    def test_same_size_edit_with_its_time_put_back_is_still_seen(self):
        wt = self.worktree('stat', age=False)
        old = time.time() - 40 * 86400
        f = wt / 'data.txt'
        f.write_text('A' * 40 + '\n')
        os.utime(f, (old, old))
        git(wt, 'add', 'data.txt')
        git(wt, 'commit', '-m', 'data')
        git(wt, 'push', '-u', 'origin', 'stat')
        git(wt, 'config', 'core.trustctime', 'false')
        # git compares change times in whole seconds: an edit in the same second as the commit stays
        # invisible to it whatever the settings, so the edit here comes a little later, as a real one would.
        time.sleep(1.2)
        f.write_text('B' * 40 + '\n')
        os.utime(f, (old, old))
        self.age(wt)
        plain = subprocess.run(['git', '--no-optional-locks', 'status', '--porcelain'], cwd=wt, env=GIT_ENV,  # ubs:ignore -- argv list
                               capture_output=True, text=True, check=True).stdout
        if plain.strip():
            self.skipTest('git sees this edit here even when told not to trust change times')
        self.age(wt)
        rows = self.scan()
        self.assertEqual(rows['stat']['group'], 'decide', rows['stat']['why'])
        self.assertIn('dirty', self.codes(rows['stat']))
        self.assertEqual(self.remove(rows['stat']['id']).returncode, 1)
        self.assertEqual(f.read_text(), 'B' * 40 + '\n')

    def test_locked_worktree_is_your_call(self):
        wt = self.worktree('kept')
        git(self.repo, 'worktree', 'lock', '--reason', 'on purpose', str(wt))
        rows = self.scan()
        self.assertEqual(rows['kept']['group'], 'decide', rows['kept']['why'])
        self.assertIn('locked', self.codes(rows['kept']))

    def test_work_saved_only_in_another_folder_is_not_finished(self):
        wt = self.worktree('peer', age=False)
        clone = self.clone(self.tmproot / 'p', 'peer-clone', age=False)
        other = self.base / 'another-folder'
        other.mkdir()
        git(other, 'init')
        for p, branch in ((wt, 'peer'), (clone, 'side')):
            git(p, 'remote', 'add', 'other', str(other))
            if branch == 'side':
                git(p, 'checkout', '-b', 'side')
            self.commit(p)
            git(p, 'push', 'other', branch)
            self.age(p)
        rows = self.scan()
        for name in ('peer', 'peer-clone'):
            self.assertEqual(rows[name]['group'], 'decide', rows[name]['why'])
            self.assertIn('local-remote', self.codes(rows[name]))
            self.assertIn('saved only on a remote that is another folder', rows[name]['why'])


class ReviewFindingsTest(Base):
    """One test for each finding of an outside review that was confirmed by running it."""

    def lender(self, name, borrower_parent):
        """A temp clone whose only unpublished commit is kept alive by a project that borrows its objects."""
        clone = self.clone(self.tmproot / name, 'lender', age=False)
        self.commit(clone, 'only.txt', 'unique', 'unpublished')
        borrower_parent.mkdir(parents=True, exist_ok=True)
        git(borrower_parent, 'clone', '--shared', str(clone), 'borrower')
        git(clone, 'reset', '--hard', 'origin/main')
        git(clone, 'reset', '--hard', 'HEAD')  # ORIG_HEAD now names the published tip
        git(clone, 'reflog', 'expire', '--expire=now', '--all')
        self.age(clone)
        return clone, borrower_parent / 'borrower'

    def test_unfinished_rebase_with_set_aside_edits_is_your_call(self):
        self.commit(self.repo, 'second.txt', 's', 'second')
        git(self.repo, 'push', 'origin', 'main')
        wt = self.worktree('rebasing', age=False)
        (wt / 'a.txt').write_text('unique, uncommitted work')
        editor = self.base / 'edit-todo'
        editor.write_text('#!/usr/bin/env python3\nimport pathlib, sys\np = pathlib.Path(sys.argv[1])\n'
                          'p.write_text(p.read_text().replace("pick ", "edit ", 1))\n')
        editor.chmod(0o755)
        subprocess.run(['git', 'rebase', '-i', '--autostash', 'HEAD~1'], cwd=wt, check=True, capture_output=True,  # ubs:ignore -- argv list
                       env={**GIT_ENV, 'GIT_SEQUENCE_EDITOR': str(editor)})
        gitdir = Path(git(wt, 'rev-parse', '--absolute-git-dir').stdout.strip())
        stash = (gitdir / 'rebase-merge' / 'autostash').read_text().strip()
        self.assertEqual(git(wt, 'status', '--porcelain').stdout, '')  # clean, and HEAD is published
        self.age(wt)
        rows = self.scan()
        self.assertEqual(rows['rebasing']['group'], 'decide', rows['rebasing']['why'])
        self.assertIn('operation', self.codes(rows['rebasing']))
        self.assertIn('a rebase is unfinished', rows['rebasing']['why'])
        self.assertEqual(self.remove(rows['rebasing']['id']).returncode, 1)
        self.assertTrue((gitdir / 'rebase-merge' / 'autostash').exists())
        self.assertEqual(git(self.repo, 'cat-file', '-t', stash).stdout.strip(), 'commit')

    def test_file_that_differs_only_in_letter_case_is_seen(self):
        (self.base / 'CaseProbe').write_text('x')
        if (self.base / 'caseprobe').exists():
            self.skipTest('this disk does not tell upper and lower case apart')
        wt = self.worktree('twins', age=False)
        git(self.repo, 'config', 'core.ignoreCase', 'true')  # as a repository moved from a Mac keeps it
        (wt / 'A.TXT').write_text('a different file from the tracked a.txt')
        plain = subprocess.run(['git', '--no-optional-locks', 'status', '--porcelain'], cwd=wt, env=GIT_ENV,  # ubs:ignore -- argv list
                               capture_output=True, text=True, check=True).stdout
        if plain.strip():
            self.skipTest('git here lists the second file even when told to ignore case')
        self.age(wt)  # after the check above, which must not make the copy look recently used
        rows = self.scan()
        self.assertEqual(rows['twins']['group'], 'decide', rows['twins']['why'])
        self.assertIn('dirty', self.codes(rows['twins']))
        self.assertEqual(self.remove(rows['twins']['id']).returncode, 1)
        self.assertTrue((wt / 'A.TXT').exists())

    def test_mount_point_inside_a_cache_folder_is_not_a_cache(self):
        wt = self.worktree('mounted', age=False)
        pkg = wt / 'node_modules' / 'local-package'
        pkg.mkdir(parents=True)
        (pkg / 'valuable.txt').write_text('lives on another disk')
        check = lambda: acs._check_cache(str(wt), 'node_modules', 'node_modules', False, acs.Budget(60))  # noqa: E731
        self.assertTrue(check()['ok'])
        real_ismount = os.path.ismount
        with mock.patch.object(os.path, 'ismount', lambda p: str(p) == str(pkg) or real_ismount(p)):
            res = check()
        self.assertFalse(res['ok'])
        self.assertIn('mount point', res['why'])
        # A Linux bind mount sits on the same disk as its parent; only the mount table shows it.
        with mock.patch.object(acs, 'linux_mount_points', lambda: {str(pkg)}):
            res = check()
        self.assertFalse(res['ok'])
        self.assertIn('mount point', res['why'])
        table = ('36 35 98:0 /mnt1 /mnt2 rw,noatime master:1 - ext3 /dev/root rw\n'
                 '40 35 0:30 / /home/a\\040b/x rw - tmpfs tmpfs rw\n')
        self.assertEqual(acs.parse_mountinfo(table), {'/mnt2', '/home/a b/x'})

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root can read every file')
    def test_unreadable_file_inside_a_cache_folder_blocks(self):
        (self.repo / '.git' / 'info' / 'exclude').write_text('node_modules/\n')
        wt = self.worktree('sealed', age=False)
        state = wt / 'node_modules' / 'service' / 'state'
        state.parent.mkdir(parents=True)
        state.write_text('unique results')
        os.chmod(state, 0)
        self.addCleanup(os.chmod, state, 0o600)
        self.age(wt)
        rows = self.scan('--allow-caches')
        self.assertEqual(rows['sealed']['group'], 'decide', rows['sealed']['why'])
        self.assertIn('cannot be read', rows['sealed']['why'])
        self.assertEqual(self.remove(rows['sealed']['id'], extra=('--allow-caches',)).returncode, 1)
        self.assertTrue(state.exists())

    def test_trimmed_plan_cannot_hide_a_project_that_borrows_from_the_copy(self):
        clone, borrower = self.lender('lend', self.home / 'Desktop')
        rows = self.scan()
        self.assertIn('dependents', self.codes(rows['lender']))
        plan = json.loads(self.plan.read_text())
        plan['copies'] = [c for c in plan['copies'] if c['path'] == str(clone)]
        plan['commons'] = []
        trimmed = self.out / 'scan-trimmed.json'
        trimmed.write_text(json.dumps(plan))
        os.chmod(trimmed, 0o600)
        res = self.remove(rows['lender']['id'], plan=trimmed)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("use this repository's git data", res.stdout)
        self.assertTrue(clone.exists())
        self.assertEqual(git(borrower, 'show', 'HEAD:only.txt').stdout, 'unique')

    def test_borrower_named_only_at_the_end_of_an_old_chat_is_found(self):
        clone, borrower = self.lender('lend2', self.home / 'misc')  # outside every search folder
        d = self.home / '.claude' / 'projects' / '-proj'
        d.mkdir(parents=True)
        lines = [json.dumps({'cwd': str(self.repo)}), json.dumps({'message': 'x' * 70000}),
                 json.dumps({'cwd': str(borrower)})]
        (d / 'chat.jsonl').write_text('\n'.join(lines) + '\n')
        old = time.time() - 10 * 86400
        os.utime(d / 'chat.jsonl', (old, old))
        rows = self.scan()
        self.assertEqual(rows['lender']['group'], 'decide', rows['lender']['why'])
        self.assertIn('dependents', self.codes(rows['lender']))
        self.assertEqual(self.remove(rows['lender']['id']).returncode, 1)
        self.assertEqual(git(borrower, 'show', 'HEAD:only.txt').stdout, 'unique')

    def test_the_address_git_really_asks_is_the_one_vetted(self):
        two = self.clone(self.tmproot / 'two', 'two-addresses', age=False)
        rewritten = self.clone(self.tmproot / 'rw', 'rewritten', age=False)
        for clone in (two, rewritten):
            self.commit(clone, 'only.txt', 'unpublished')
            inside = clone / '.git' / 'offline.git'
            git(clone, 'clone', '--bare', str(clone), str(inside))
            if clone is two:  # git asks the first address; the last one is the real remote
                git(clone, 'remote', 'set-url', 'origin', str(inside))
                git(clone, 'remote', 'set-url', '--add', 'origin', str(self.remote))
            else:             # the configured address is the real remote, but git rewrites it
                git(clone, 'config', f'url.{inside}.insteadOf', str(self.remote))
            git(clone, 'fetch', 'origin')
            self.age(clone)
        rows = self.scan()
        for name, clone in (('two-addresses', two), ('rewritten', rewritten)):
            self.assertEqual(rows[name]['group'], 'decide', rows[name]['why'])
            self.assertIn('local-remote', self.codes(rows[name]))
            self.assertEqual(self.remove(rows[name]['id']).returncode, 1)
            self.assertTrue(clone.exists())

    def test_fetched_branch_the_remote_dropped_blocks_removal(self):
        clone = self.clone(self.tmproot / 'f', 'fetched', age=False)
        git(self.repo, 'checkout', '-b', 'temporary')
        self.commit(self.repo, 'only.txt', 'later deleted from the server', 'temporary')
        git(self.repo, 'push', 'origin', 'temporary')
        git(clone, 'fetch', 'origin', 'temporary:refs/remotes/origin/temporary')
        git(self.repo, 'checkout', 'main')
        git(self.repo, 'push', 'origin', '--delete', 'temporary')
        self.age(clone)
        rows = self.scan()
        self.assertEqual(rows['fetched']['group'], 'done')  # the cached refs are the thing in question
        res = self.remove(rows['fetched']['id'])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn('no longer on the remote', res.stdout)
        self.assertEqual(git(clone, 'show', 'refs/remotes/origin/temporary:only.txt').stdout,
                         'later deleted from the server')

    def test_ref_git_skips_with_only_a_warning_is_uncertainty(self):
        clone = self.clone(self.tmproot / 'b', 'renamed-ref', age=False)
        git(clone, 'checkout', '-b', 'unfinished')
        self.commit(clone, 'only.txt', 'unique unfinished work')
        git(clone, 'checkout', 'main')
        git(clone, 'reflog', 'expire', '--expire=now', '--all')
        heads = clone / '.git' / 'refs' / 'heads'
        os.rename(heads / 'unfinished', heads / 'unfinished (conflicted copy)')  # what a sync tool does
        self.age(clone)
        rows = self.scan()
        self.assertEqual(rows['renamed-ref']['group'], 'decide', rows['renamed-ref']['why'])
        self.assertIn('unknown', self.codes(rows['renamed-ref']))
        self.assertIn('broken name', rows['renamed-ref']['why'])
        self.assertEqual(self.remove(rows['renamed-ref']['id']).returncode, 1)
        self.assertTrue(clone.exists())

    def test_linked_chat_record_is_read_and_a_dead_link_is_uncertainty(self):
        wt = self.worktree('linked')
        synced = self.base / 'synced'
        synced.mkdir()
        (synced / 'chat.jsonl').write_text(json.dumps({'cwd': str(wt)}) + '\n')
        d = self.home / '.claude' / 'projects' / '-proj'
        d.mkdir(parents=True)
        os.symlink(synced / 'chat.jsonl', d / 'chat.jsonl')
        rows = self.scan()
        self.assertEqual(rows['linked']['group'], 'recent', rows['linked']['why'])
        os.unlink(d / 'chat.jsonl')
        os.symlink(self.base / 'nowhere.jsonl', d / 'gone.jsonl')
        rows = self.scan()
        self.assertIn('owners-incomplete', self.codes(rows['linked']))

    def test_record_that_names_no_folder_is_a_warning_not_a_block(self):
        self.worktree('nofolder')
        d = self.home / 'Library/Application Support/Claude/claude-code-sessions/a/b'
        d.mkdir(parents=True)
        (d / 'local_x.json').write_text(json.dumps({'sessionId': 'x', 'title': 't', 'isArchived': False,
                                                    'lastActivityAt': int(time.time() * 1000)}))
        rows = self.scan()
        self.assertEqual(rows['nofolder']['group'], 'done', rows['nofolder']['why'])
        self.assertTrue(any('name no working folder' in w for w in self.report['warnings']), self.report['warnings'])


class MergedWorkTest(Base):
    """Work that landed on the remote by another route: a pull request head, a rebased or
    squashed commit, a detached HEAD whose branch was deleted after its pull request merged."""

    def row_for(self, path, prs=None, slug='o/r', head_oids=None):
        cfg = acs.Config(home=self.home, temp_roots=[self.tmproot], github=False)
        cfg.copy_paths = {str(path)}
        row = acs.inspect_one(str(path), 'Claude Code', cfg, [], acs.ProcEvidence('ok'), with_size=False)
        if prs is not None:
            row['git']['slug'] = slug
            acs.attach_prs(row, prs, True, str(path))
            cfg.github = True
        else:
            row['pr'] = {'state': 'off', 'items': []}
        if head_oids is not None:
            row['pr']['head_oids'] = head_oids
        acs.finish_row(row, cfg)
        return row, cfg

    def pr(self, oid, state='MERGED', number=5, name='gone-branch'):
        return {'number': number, 'state': state, 'title': 't', 'headRefName': name, 'headRefOid': oid,
                'isCrossRepository': False}

    def test_draft_whose_files_all_landed_is_finished_and_removable(self):
        wt = self.worktree('draft', age=False)
        self.commit(wt, 'b.txt', 'final text', 'draft')
        git(wt, 'reset', '--hard', 'main')
        # The same file content reaches the remote in a different commit (a squash merge).
        self.commit(self.repo, 'b.txt', 'final text', 'squash merge')
        git(self.repo, 'push', 'origin', 'main')
        git(wt, 'fetch', 'origin')
        git(wt, 'reset', '--hard', 'origin/main')
        self.age(wt)
        row = self.scan()['draft']
        self.assertEqual(row['group'], 'done', row['why'])
        self.assertIn('their messages, authors and dates would be lost', row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(wt.exists())

    def test_draft_with_a_file_version_found_nowhere_else_stays(self):
        wt = self.worktree('draft2', age=False)
        self.commit(wt, 'b.txt', 'draft wording that never landed', 'draft')
        git(wt, 'reset', '--hard', 'main')
        self.commit(self.repo, 'b.txt', 'final text', 'squash merge')
        git(self.repo, 'push', 'origin', 'main')
        git(wt, 'fetch', 'origin')
        git(wt, 'reset', '--hard', 'origin/main')
        self.age(wt)
        row = self.scan()['draft2']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('private-history', self.codes(row))
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertTrue(wt.exists())

    def test_amended_commit_in_a_clone_is_saved_by_its_pushed_twin(self):
        c = self.clone(self.tmproot / 'c1', age=False)
        self.commit(c, 'b.txt', 'same', 'first wording')
        git(c, 'commit', '--amend', '-m', 'second wording')
        git(c, 'push', 'origin', 'HEAD:main')
        git(c, 'fetch', 'origin')
        self.age(c)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'done', row['why'])
        res = self.remove(row['id'])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(c.exists())

    def test_submodule_entry_is_never_proven_by_content(self):
        wt = self.worktree('sub', age=False)
        git(wt, 'update-index', '--add', '--cacheinfo', '160000,' + head(self.repo) + ',vendor')
        git(wt, 'commit', '-m', 'add gitlink')
        sha = head(wt)
        git(wt, 'reset', '--hard', 'main')
        row, _ = self.row_for(wt)
        self.assertTrue(row['git']['private_unpublished'], row['git'])
        self.assertEqual(acs.unproven_by_content(str(wt), [sha], acs.objects_reachable(str(wt), ['--remotes'])),
                         [sha])

    def test_too_many_commits_are_not_checked_file_by_file(self):
        with mock.patch.object(acs, 'CONTENT_CHECK_MAX', 1):
            self.assertEqual(acs.unproven_by_content(str(self.repo), ['a' * 40, 'b' * 40], set()), ['a' * 40, 'b' * 40])

    def test_failed_object_listing_proves_nothing(self):
        self.assertIsNone(acs.unproven_by_content(str(self.repo), ['a' * 40], None))

    def test_pull_request_head_saves_reflog_history(self):
        wt = self.worktree('prhead', age=False)
        self.commit(wt, 'b.txt', 'pr work', 'pr work')
        sha = head(wt)
        git(wt, 'push', 'origin', 'HEAD:refs/pull/5/head')
        git(wt, 'checkout', '--detach', 'main')
        git(self.repo, 'branch', '-D', 'prhead')
        self.age(wt)
        row, cfg = self.row_for(wt, head_oids=[])
        self.assertTrue(row['git']['private_unpublished'])
        row, cfg = self.row_for(wt, head_oids=[sha])
        self.assertEqual(row['git']['private_unpublished'], 0, row['why'])
        self.assertTrue(acs.live_remote_check(row, [str(wt)])[0])
        # The remote dropping that pull request head is caught by the live check.
        git(self.remote, 'update-ref', '-d', 'refs/pull/5/head')
        ok, detail = acs.live_remote_check(row, [str(wt)])
        self.assertFalse(ok)
        self.assertIn('not on the remote', detail)

    def test_detached_head_of_a_merged_pull_request_is_finished(self):
        wt = self.worktree('det', age=False)
        self.commit(wt, 'b.txt', 'feature', 'feature')
        sha = head(wt)
        git(wt, 'push', 'origin', 'HEAD:refs/pull/7/head')
        git(wt, 'checkout', '--detach', sha)
        git(self.repo, 'branch', '-D', 'det')
        self.age(wt)
        row, cfg = self.row_for(wt, prs=[])
        self.assertEqual(row['group'], 'decide', row['why'])
        row, cfg = self.row_for(wt, prs=[self.pr(sha)])
        self.assertEqual(row['pr']['covers_head'], 5)
        self.assertEqual(row['group'], 'done', row['why'])
        self.assertTrue(acs.live_remote_check(row, [str(wt)])[0])

    def test_detached_head_inside_a_merged_pull_request_is_finished(self):
        wt = self.worktree('det2', age=False)
        self.commit(wt, 'b.txt', 'one', 'one')
        mid = head(wt)
        self.commit(wt, 'c.txt', 'two', 'two')
        top = head(wt)
        git(wt, 'push', 'origin', 'HEAD:refs/pull/8/head')
        git(wt, 'checkout', '--detach', mid)
        git(self.repo, 'branch', '-D', 'det2')
        self.age(wt)
        row, _ = self.row_for(wt, prs=[self.pr(top, number=8)])
        self.assertEqual(row['group'], 'done', row['why'])

    def test_detached_head_in_an_open_pull_request_is_not_finished(self):
        wt = self.worktree('det3', age=False)
        self.commit(wt, 'b.txt', 'wip', 'wip')
        sha = head(wt)
        git(wt, 'checkout', '--detach', sha)
        git(self.repo, 'branch', '-D', 'det3')
        self.age(wt)
        row, _ = self.row_for(wt, prs=[self.pr(sha, state='OPEN')])
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('open-pr', self.codes(row))

    def test_fork_pull_request_does_not_cover_a_detached_head(self):
        wt = self.worktree('det4', age=False)
        self.commit(wt, 'b.txt', 'x', 'x')
        sha = head(wt)
        git(wt, 'checkout', '--detach', sha)
        git(self.repo, 'branch', '-D', 'det4')
        self.age(wt)
        fork = dict(self.pr(sha), isCrossRepository=True)
        row, _ = self.row_for(wt, prs=[fork])
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertFalse(row['pr']['covers_head'])

    def test_detached_head_already_in_main_ignores_later_pull_requests(self):
        wt = self.worktree('det5', detach='main')
        self.commit(self.repo, 'later.txt', 'x', 'later')
        git(self.repo, 'push', 'origin', 'main')
        row, _ = self.row_for(wt, prs=[self.pr(head(self.repo), state='OPEN')])
        self.assertEqual(row['pr']['items'], [])
        self.assertNotIn('open-pr', self.codes(row))


class CursorChatsTest(Base):
    """Cursor chat records name no working folder; the workspace name and the Cursor
    worktrees a chat mentions stand in for it."""

    def cursor_chat(self, workspace, lines, cid='c1', days_ago=0.1, sub=False):
        slug = re.sub(r'[^A-Za-z0-9]+', '-', str(workspace)).strip('-')
        d = self.home / '.cursor' / 'projects' / slug / 'agent-transcripts' / cid
        if sub:
            d = d / 'subagents'
        d.mkdir(parents=True, exist_ok=True)
        f = d / f'{cid}.jsonl'
        f.write_text(''.join(json.dumps(x) + '\n' for x in lines))
        stamp = time.time() - days_ago * 86400
        os.utime(f, (stamp, stamp))
        return f

    def cursor_worktree(self, name):
        path = self.home / '.cursor' / 'worktrees' / name / 'proj'
        path.parent.mkdir(parents=True)
        git(self.repo, 'worktree', 'add', '-b', name, str(path))
        self.age(path)
        return path

    def ask(self, text):
        return {'role': 'user', 'message': {'content': [{'type': 'text',
                                                         'text': f'<user_query>\n{text}\n</user_query>'}]}}

    def tool(self, path):
        return {'role': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Read',
                                                              'input': {'path': str(path) + '/README.md'}}]}}

    def test_a_cursor_worktree_named_in_a_recent_chat_is_recent(self):
        wt = self.cursor_worktree('tide-1')
        self.cursor_chat(self.repo, [self.ask('Build the tide chart'), self.tool(wt)])
        row = self.scan()['proj']
        self.assertEqual(row['kind'], 'Cursor')
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertEqual(row['chat'], 'Cursor: Build the tide chart')

    def test_an_old_cursor_chat_does_not_hold_a_finished_copy(self):
        wt = self.cursor_worktree('tide-2')
        self.cursor_chat(self.repo, [self.ask('Old work'), self.tool(wt)], days_ago=30)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'done', row['why'])
        self.assertEqual(row['chat'], 'Cursor: Old work')

    def test_a_chat_opened_on_a_copy_is_matched_by_its_workspace_name(self):
        wt = self.worktree('opened-in-cursor')
        self.cursor_chat(wt, [self.ask('Fix the tests')])
        row = self.scan()['opened-in-cursor']
        self.assertEqual(row['group'], 'recent', row['why'])
        self.assertIn('Cursor', row['chat'])

    def test_an_active_cursor_chat_with_unsaved_files_is_in_use(self):
        wt = self.cursor_worktree('tide-3')
        (wt / 'notes.txt').write_text('unsaved')
        self.cursor_chat(self.repo, [self.ask('Keep going'), self.tool(wt)], days_ago=0.01)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'inuse', row['why'])

    def test_a_subagent_chat_counts_too(self):
        wt = self.cursor_worktree('tide-4')
        self.cursor_chat(self.repo, [self.ask('Helper'), self.tool(wt)], cid='s9', sub=True)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'recent', row['why'])

    def test_an_unreadable_cursor_chat_blocks_finished(self):
        self.worktree('plain')
        f = self.cursor_chat(self.repo, [self.ask('x')], days_ago=30)
        os.chmod(f, 0)
        self.addCleanup(os.chmod, f, 0o600)
        if os.access(f, os.R_OK):
            self.skipTest('running as a user who can read anything')
        row = self.scan()['plain']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('owners-incomplete', self.codes(row))

    def test_a_chat_with_no_folder_is_only_a_warning(self):
        self.worktree('plain2')
        d = self.home / '.cursor' / 'projects' / 'empty-window' / 'agent-transcripts' / 'z'
        d.mkdir(parents=True)
        (d / 'z.jsonl').write_text(json.dumps(self.ask('hello')) + '\n')
        row = self.scan()['plain2']
        self.assertEqual(row['group'], 'done', row['why'])
        self.assertTrue(any('Cursor chat' in w for w in self.report['warnings']), self.report['warnings'])

    def test_workspace_names_match_every_folder_that_fits(self):
        root = self.base / 'ws'
        (root / 'a-b' / 'c').mkdir(parents=True)
        (root / 'a' / 'b-c').mkdir(parents=True)
        (root / 'a.b' / 'x').mkdir(parents=True)
        got = acs.cursor_workspace('a-b-c', root=str(root))
        self.assertEqual(sorted(got), sorted([str(root / 'a-b' / 'c'), str(root / 'a' / 'b-c')]))
        self.assertEqual(acs.cursor_workspace('a-b-x', root=str(root)), [str(root / 'a.b' / 'x')])
        self.assertEqual(acs.cursor_workspace('nothing-here', root=str(root)), [])


class CacheSettingsTest(Base):
    """Folder names the user lists as rebuildable, linked cache folders, and the few files
    tools write on their own. All only with --allow-caches."""

    def setUp(self):
        super().setUp()
        (self.repo / '.git' / 'info' / 'exclude').write_text(
            '.ai_cache/\noutput/\nnode_modules\n.DS_Store\nnext-env.d.ts\n*.tsbuildinfo\nnotes.txt\n')
        self.settings = self.home / '.config' / 'agent-copy-sort' / 'settings.json'

    def write_settings(self, names, mode=0o600):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps({'cache_folders': names}))
        os.chmod(self.settings, mode)

    def filled(self, name, files):
        wt = self.worktree(name, age=False)
        for rel, text in files.items():
            p = wt / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.age(wt)
        return wt

    def test_listed_folder_is_a_cache_only_with_the_flag(self):
        self.write_settings(['.ai_cache'])
        self.filled('ai', {'.ai_cache/run1/answer.json': '{}'})
        self.assertEqual(self.scan()['ai']['group'], 'decide')
        time.sleep(1.1)
        row = self.scan('--allow-caches')['ai']
        self.assertEqual(row['group'], 'done', row['why'])
        self.assertEqual(self.report['settings']['cache_folders'], ['.ai_cache'])

    def test_unlisted_folder_still_blocks(self):
        self.write_settings(['.ai_cache'])
        self.filled('out', {'output/report.log': 'x'})
        row = self.scan('--allow-caches')['out']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_listed_folder_holding_a_secret_still_blocks(self):
        self.write_settings(['output'])
        self.filled('sec', {'output/.env': 'KEY=1'})
        row = self.scan('--allow-caches')['sec']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('.env is not a cache file', row['why'])

    def test_settings_file_others_can_change_is_refused(self):
        self.write_settings(['output'], mode=0o666)
        res = self.cli('scan', extra=('--allow-caches',))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('can be changed by other users', res.stderr)

    def test_bad_names_are_refused(self):
        for bad in (['.git'], ['a/b'], ['..'], [''], ['keys.pem'], 'output', [7]):
            self.write_settings(bad)
            res = self.cli('scan', extra=('--allow-caches',))
            self.assertEqual(res.returncode, 2, (bad, res.stdout + res.stderr))

    def test_cache_names_are_ignored_without_the_flag(self):
        self.write_settings(['output', '.git'])
        self.filled('noflag', {'output/x': 'x'})
        row = self.scan()['noflag']
        self.assertEqual(row['group'], 'decide')

    def test_changed_settings_refuse_removal_until_a_new_scan(self):
        self.write_settings(['.ai_cache'])
        self.filled('ch', {'.ai_cache/a': 'x'})
        row = self.scan('--allow-caches')['ch']
        self.assertEqual(row['group'], 'done', row['why'])
        self.write_settings(['.ai_cache', 'output'])
        res = self.remove(row['id'], extra=('--allow-caches',))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn('changed after this scan', res.stderr)

    def test_linked_node_modules_goes_without_touching_its_target(self):
        target = self.repo / 'node_modules'
        (target / 'left-pad').mkdir(parents=True)
        (target / 'left-pad' / 'index.js').write_text('x')
        wt = self.worktree('linked', age=False)
        os.symlink(target, wt / 'node_modules')
        self.age(wt)
        self.assertEqual(self.scan()['linked']['group'], 'decide')
        time.sleep(1.1)
        row = self.scan('--allow-caches')['linked']
        self.assertEqual(row['group'], 'done', row['why'])
        res = self.remove(row['id'], extra=('--allow-caches',))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(wt.exists())
        self.assertEqual((target / 'left-pad' / 'index.js').read_text(), 'x')

    def test_link_to_a_file_or_with_another_name_still_blocks(self):
        f = self.base / 'outside.txt'
        f.write_text('x')
        wt = self.worktree('lf', age=False)
        os.symlink(f, wt / 'node_modules')
        os.symlink(self.repo, wt / 'notes.txt')
        self.age(wt)
        row = self.scan('--allow-caches')['lf']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_tool_written_files_are_caches(self):
        self.filled('tw', {'.DS_Store': 'x', 'app/next-env.d.ts': '/// <reference types="next" />\n',
                           'tsconfig.tsbuildinfo': '{}'})
        self.assertEqual(self.scan()['tw']['group'], 'decide')
        time.sleep(1.1)
        row = self.scan('--allow-caches')['tw']
        self.assertEqual(row['group'], 'done', row['why'])

    def test_a_tool_written_name_that_is_a_folder_or_link_still_blocks(self):
        wt = self.worktree('twd', age=False)
        (wt / '.DS_Store').mkdir()
        (wt / '.DS_Store' / 'inner').write_text('x')
        os.symlink(self.base / 'nowhere', wt / 'next-env.d.ts')
        self.age(wt)
        row = self.scan('--allow-caches')['twd']
        self.assertEqual(row['group'], 'decide', row['why'])


class ToolOwnedFilesTest(Base):
    """mypy's cache database and files an installed Python package shipped do not count as
    "not a cache file"; any other database, key or certificate still does."""

    def setUp(self):
        super().setUp()
        (self.repo / '.git' / 'info' / 'exclude').write_text('.mypy_cache/\n.venv/\n')

    def venv_with(self, name, rel, data, record=True, tamper=False):
        wt = self.worktree(name, age=False)
        venv = wt / '.venv'
        site = venv / 'lib' / 'python3.11' / 'site-packages'
        (site / 'certifi').mkdir(parents=True)
        (venv / 'pyvenv.cfg').write_text('home = /usr')
        (site / rel).write_bytes(data)
        info = site / 'certifi-2026.1.dist-info'
        info.mkdir()
        import base64 as b64, hashlib as hl
        digest = b64.urlsafe_b64encode(hl.sha256(data).digest()).rstrip(b'=').decode()
        rows = [f'{rel},sha256={digest},{len(data)}'] if record else []
        (info / 'RECORD').write_text('\n'.join(rows + ['certifi-2026.1.dist-info/RECORD,,']) + '\n')
        (info / 'INSTALLER').write_text('pip\n')
        if tamper:
            (site / rel).write_bytes(data + b'changed')
        self.age(wt)
        return wt

    def test_packaged_certificate_bundle_is_part_of_the_cache(self):
        self.venv_with('v1', 'certifi/cacert.pem', b'-----BEGIN CERTIFICATE-----\n')
        row = self.scan('--allow-caches')['v1']
        self.assertEqual(row['group'], 'done', row['why'])

    def test_a_key_the_package_did_not_ship_still_blocks(self):
        self.venv_with('v2', 'certifi/cacert.pem', b'x', record=False)
        row = self.scan('--allow-caches')['v2']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('cacert.pem is not a cache file', row['why'])

    def test_a_changed_packaged_file_still_blocks(self):
        self.venv_with('v3', 'certifi/cacert.pem', b'x', tamper=True)
        row = self.scan('--allow-caches')['v3']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_mypy_cache_database_is_part_of_the_cache(self):
        wt = self.worktree('m1', age=False)
        (wt / '.mypy_cache' / '3.11').mkdir(parents=True)
        con = sqlite3.connect(wt / '.mypy_cache' / '3.11' / 'cache.db')
        con.execute('CREATE TABLE files2 (path TEXT UNIQUE NOT NULL, mtime REAL, data BLOB)')
        con.execute("insert into files2 values ('m', 1.0, x'00')")
        con.commit()
        con.close()
        self.age(wt)
        row = self.scan('--allow-caches')['m1']
        self.assertEqual(row['group'], 'done', row['why'])

    def test_a_database_with_other_tables_in_mypy_cache_still_blocks(self):
        wt = self.worktree('m3', age=False)
        (wt / '.mypy_cache' / '3.11').mkdir(parents=True)
        con = sqlite3.connect(wt / '.mypy_cache' / '3.11' / 'cache.db')
        con.execute('CREATE TABLE files2 (path TEXT UNIQUE NOT NULL, mtime REAL, data BLOB)')
        con.execute('CREATE TABLE notes (body TEXT)')
        con.commit()
        con.close()
        self.age(wt)
        row = self.scan('--allow-caches')['m3']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_other_databases_in_mypy_cache_still_block(self):
        wt = self.worktree('m2', age=False)
        (wt / '.mypy_cache' / '3.11' / 'deep').mkdir(parents=True)
        (wt / '.mypy_cache' / '3.11' / 'deep' / 'cache.db').write_text('x')
        (wt / '.mypy_cache' / 'notes.db').write_text('x')
        self.age(wt)
        row = self.scan('--allow-caches')['m2']
        self.assertEqual(row['group'], 'decide', row['why'])


class FifthReviewTest(Base):
    """The fifth outside review (2026-12-01), one test per finding."""

    def gone_from_main(self, wt, name):
        git(wt, 'checkout', '--detach', 'main')
        git(self.repo, 'branch', '-D', name)
        self.age(wt)

    # 1. A mount at the cache root itself.
    def test_f1_mount_at_the_cache_root_blocks(self):
        wt = self.worktree('f1', age=False)
        (wt / 'node_modules').mkdir()
        (wt / 'node_modules' / 'i.js').write_text('x')
        base = str(wt / 'node_modules')
        with mock.patch.object(acs, 'linux_mount_points', return_value={acs.real(base)}):
            res = acs._check_cache(str(wt), 'node_modules', 'node_modules', False, acs.Budget(60))
        self.assertFalse(res['ok'], res)
        self.assertIn('mount', res['why'])
        with mock.patch.object(acs.os.path, 'ismount', side_effect=lambda p: os.path.realpath(p) == acs.real(base)):
            res = acs._check_cache(str(wt), 'node_modules', 'node_modules', False, acs.Budget(60))
        self.assertFalse(res['ok'], res)

    def test_f1_mount_between_the_copy_and_the_cache_blocks(self):
        wt = self.worktree('f1b', age=False)
        (wt / 'pkg' / '__pycache__').mkdir(parents=True)
        (wt / 'pkg' / '__pycache__' / 'm.pyc').write_text('x')
        mid = acs.real(str(wt / 'pkg'))
        with mock.patch.object(acs, 'linux_mount_points', return_value={mid}):
            res = acs._check_cache(str(wt), 'pkg/__pycache__', '__pycache__', False, acs.Budget(60))
        self.assertFalse(res['ok'], res)

    # 2. A commit whose blobs all exist remotely but whose tree does not.
    def test_f2_rename_only_commit_is_not_saved(self):
        wt = self.worktree('f2', age=False)
        git(wt, 'mv', 'a.txt', 'deployment-enabled.txt')
        git(wt, 'commit', '-m', 'activate')
        self.gone_from_main(wt, 'f2')
        row = self.scan()['f2']
        self.assertEqual(row['group'], 'decide', row['why'])
        self.assertIn('private-history', self.codes(row))

    def test_f2_mode_only_commit_is_not_saved(self):
        wt = self.worktree('f2m', age=False)
        os.chmod(wt / 'a.txt', 0o755)
        git(wt, 'update-index', '--chmod=+x', 'a.txt')
        git(wt, 'commit', '-m', 'make it executable')
        self.gone_from_main(wt, 'f2m')
        row = self.scan()['f2m']
        self.assertEqual(row['group'], 'decide', row['why'])

    # 3. A user-wide clean filter that makes a same-size edit look clean.
    def test_f3_user_wide_clean_filter_on_a_tracked_file_blocks(self):
        (self.repo / '.gitattributes').write_text('credentials.txt filter=scrub\n')
        (self.repo / 'credentials.txt').write_text('TOKEN=00000000\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'creds')
        git(self.repo, 'push', 'origin', 'main')
        (self.home / '.gitconfig').write_text('[filter "scrub"]\n\tclean = sed s/^TOKEN=.*/TOKEN=00000000/\n')
        wt = self.worktree('f3', detach='main', age=False)
        (wt / 'credentials.txt').write_text('TOKEN=abcdefgh\n')
        self.age(wt)
        row = self.scan()['f3']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_f3_a_filter_no_tracked_file_uses_does_not_block(self):
        (self.home / '.gitconfig').write_text('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n')
        self.worktree('f3b')
        row = self.scan()['f3b']
        self.assertEqual(row['group'], 'done', row['why'])

    # 4. Replacement refs that graft local history onto a remote commit.
    def test_f4_replaced_history_is_not_saved(self):
        c = self.clone(self.tmproot / 'f4', age=False)
        git(c, 'switch', '--orphan', 'local-prehistory')
        (c / 'only-here.txt').write_text('unique')
        git(c, 'add', '.')
        git(c, 'commit', '-m', 'local prehistory')
        git(c, 'replace', '--graft', 'origin/main', 'HEAD')
        git(c, 'switch', 'main')
        git(c, 'branch', '-D', 'local-prehistory')
        self.age(c)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'decide', row['why'])

    # 5. The reftable ref format keeps reflogs where the tool does not look.
    def test_f5_reftable_repository_is_not_inspected(self):
        parent = self.tmproot / 'f5'
        parent.mkdir()
        r = git(parent, 'clone', '--ref-format=reftable', str(self.remote), 'proj', check=False)
        if r.returncode != 0:
            self.skipTest('this git cannot make a reftable clone')
        c = parent / 'proj'
        git(c, 'switch', '--detach', 'origin/main')
        self.commit(c, 'only-here.txt', 'unique', 'experiment')
        git(c, 'switch', '--detach', 'origin/main')
        self.age(c)
        row = self.scan()['proj']
        self.assertEqual(row['group'], 'decide', row['why'])

    # 6. A packaged file installed from a local folder exists nowhere else.
    def venv(self, name, installer=True, direct_url=False):
        (self.repo / '.git' / 'info' / 'exclude').write_text('.venv/\n')
        wt = self.worktree(name, age=False)
        venv = wt / '.venv'
        site = venv / 'lib' / 'python3.11' / 'site-packages'
        (site / 'personal_data').mkdir(parents=True)
        (venv / 'pyvenv.cfg').write_text('home = /usr')
        data = b'unique measurements'
        (site / 'personal_data' / 'measurements.sqlite').write_bytes(data)
        info = site / 'personal_data-0.0.1.dist-info'
        info.mkdir()
        import base64 as b64, hashlib as hl
        digest = b64.urlsafe_b64encode(hl.sha256(data).digest()).rstrip(b'=').decode()
        (info / 'RECORD').write_text(f'personal_data/measurements.sqlite,sha256={digest},{len(data)}\n')
        if installer:
            (info / 'INSTALLER').write_text('pip\n')
        if direct_url:
            (info / 'direct_url.json').write_text('{"url": "file:///tmp/pkg", "dir_info": {}}')
        self.age(wt)
        return wt

    def test_f6_package_installed_from_a_local_folder_blocks(self):
        self.venv('f6', direct_url=True)
        row = self.scan('--allow-caches')['f6']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_f6_package_without_an_installer_record_blocks(self):
        self.venv('f6b', installer=False)
        row = self.scan('--allow-caches')['f6b']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_f6_package_installed_from_an_index_is_rebuildable(self):
        self.venv('f6c')
        row = self.scan('--allow-caches')['f6c']
        self.assertEqual(row['group'], 'done', row['why'])

    # 7. next-env.d.ts holding hand-written declarations.
    def test_f7_hand_written_next_env_blocks(self):
        (self.repo / '.git' / 'info' / 'exclude').write_text('next-env.d.ts\n')
        wt = self.worktree('f7', age=False)
        (wt / 'next-env.d.ts').write_text('/// <reference types="next" />\n\ndeclare module "legacy" {\n'
                                          '  export function authorize(n: number): Promise<string>;\n}\n')
        self.age(wt)
        row = self.scan('--allow-caches')['f7']
        self.assertEqual(row['group'], 'decide', row['why'])

    def test_f7_generated_next_env_is_rebuildable(self):
        (self.repo / '.git' / 'info' / 'exclude').write_text('next-env.d.ts\n')
        wt = self.worktree('f7b', age=False)
        (wt / 'next-env.d.ts').write_text(
            '/// <reference types="next" />\n/// <reference types="next/image-types/global" />\n'
            'import "./.next/types/routes.d.ts";\n\n// NOTE: This file should not be edited\n'
            '// see https://nextjs.org/docs/app/api-reference/config/typescript for more information.\n')
        self.age(wt)
        row = self.scan('--allow-caches')['f7b']
        self.assertEqual(row['group'], 'done', row['why'])

    # 8. A Cursor chat opened on a copy whose folder name slugs to nothing.
    def test_f8_cursor_chat_on_a_copy_with_a_non_ascii_name_is_matched(self):
        wt = self.worktree('日本語')
        slug = re.sub(r'[^A-Za-z0-9]+', '-', str(wt)).strip('-')
        d = self.home / '.cursor' / 'projects' / slug / 'agent-transcripts' / 's'
        d.mkdir(parents=True)
        (d / 's.jsonl').write_text(json.dumps({'role': 'user', 'message': {'content': [
            {'type': 'text', 'text': '<user_query>Continue</user_query>'}]}}) + '\n')
        row = self.scan()['日本語']
        self.assertEqual(row['group'], 'recent', row['why'])

    def test_f8_cursor_chat_naming_a_claude_worktree_is_matched(self):
        wt = self.worktree('named-in-cursor')
        d = self.home / '.cursor' / 'projects' / 'somewhere-else' / 'agent-transcripts' / 's'
        d.mkdir(parents=True)
        (d / 's.jsonl').write_text(json.dumps({'role': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Read', 'input': {'path': str(wt) + '/a.txt'}}]}}) + '\n')
        row = self.scan()['named-in-cursor']
        self.assertEqual(row['group'], 'recent', row['why'])


class ReadmeTest(unittest.TestCase):
    def test_readme_pictures_exist_and_none_are_left_over(self):
        root = Path(__file__).parents[1]
        used = set(re.findall(r'docs/img/[\w.-]+', (root / 'README.md').read_text()))
        self.assertTrue(used)
        for rel in sorted(used):
            self.assertTrue((root / rel).is_file(), f'README shows {rel}, which is missing')
        have = {f'docs/img/{p.name}' for p in (root / 'docs' / 'img').iterdir()}
        self.assertEqual(have, used, 'docs/img holds a picture the README does not show')

    def test_readme_quotes_messages_the_tool_really_prints(self):
        readme = (Path(__file__).parents[1] / 'README.md').read_text()
        script = SCRIPT.read_text()
        for message in ('GitHub CLI (gh) not available; pull requests were not checked.',
                        'Running programs could not be fully checked',
                        'Not fully checked before the time limit; run the scan again.',
                        'can be read by other users'):
            self.assertIn(message, readme)
            self.assertIn(message, script)
        for option in re.findall(r'^\| `(--[a-z-]+)', readme, re.M):
            self.assertIn(f"'{option}'", script, f'README lists {option}, which the tool does not have')


if __name__ == '__main__':
    unittest.main()
