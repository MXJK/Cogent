from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from ai_agent_platform.agents.coding.context import load_project_instructions
from ai_agent_platform.integrations.tools import ToolCall, ToolExecutionContext
from ai_agent_platform.repositories import InMemoryWorkspaceRepository
from ai_agent_platform.services import WorkspaceNotFoundError, WorkspaceRootConflictError, WorkspaceService, WorkspaceValidationError
from ai_agent_platform.tools import register_repository_tools
from ai_agent_platform.integrations.tools import ToolRegistry

class WorkspaceServiceTests(unittest.TestCase):

    def test_translates_concurrent_unique_root_conflict(self) -> None:

        class UniqueViolation(Exception):
            sqlstate = '23505'

        class RacingStore(InMemoryWorkspaceRepository):

            def upsert(self, *, workspace_id: str, root_path: str):
                raise UniqueViolation('unique root')
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = WorkspaceService(store=RacingStore(), allowed_roots=(str(root),))
            with self.assertRaisesRegex(WorkspaceRootConflictError, 'already registered'):
                service.register(workspace_id='racing', root_path=str(root))

    def test_update_only_affects_new_root_snapshots_and_isolates_workspaces(self) -> None:
        with TemporaryDirectory() as temp_dir:
            allowed = Path(temp_dir)
            first = allowed / 'first'
            second = allowed / 'second'
            first.mkdir()
            second.mkdir()
            service = WorkspaceService(store=InMemoryWorkspaceRepository(), allowed_roots=(str(allowed),))
            service.register(workspace_id='alpha', root_path=str(first))
            old_snapshot = service.resolve_for_run('alpha')
            service.register(workspace_id='alpha', root_path=str(second))
            service.register(workspace_id='beta', root_path=str(first))
            self.assertEqual(old_snapshot, str(first.resolve()))
            self.assertEqual(service.resolve_for_run('alpha'), str(second.resolve()))
            self.assertEqual(service.resolve_for_run('beta'), str(first.resolve()))

    def test_rejects_root_outside_allowed_boundary(self) -> None:
        with TemporaryDirectory() as allowed_dir, TemporaryDirectory() as outside_dir:
            service = WorkspaceService(store=InMemoryWorkspaceRepository(), allowed_roots=(allowed_dir,))
            with self.assertRaises(WorkspaceValidationError):
                service.register(workspace_id='outside', root_path=outside_dir)

    def test_remove_hides_workspace_and_reregister_restores_it(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / 'project'
            workspace.mkdir()
            service = WorkspaceService(store=InMemoryWorkspaceRepository(), allowed_roots=(str(root),))
            created = service.register(workspace_id='project', root_path=str(workspace))
            removed = service.remove('project')
            self.assertIsNotNone(removed.removed_at)
            self.assertEqual(service.list(), [])
            with self.assertRaises(WorkspaceNotFoundError):
                service.get('project')
            with self.assertRaises(WorkspaceNotFoundError):
                service.resolve_for_run('project')
            restored = service.register(workspace_id='project', root_path=str(workspace))
            self.assertIsNone(restored.removed_at)
            self.assertEqual(restored.created_at, created.created_at)
            self.assertEqual(restored.revision, created.revision)

    def test_purge_ephemeral_leaves_no_workspace_tombstone(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / 'eval'
            workspace.mkdir()
            service = WorkspaceService(store=InMemoryWorkspaceRepository(), allowed_roots=(str(root),))
            service.register(workspace_id='eval', root_path=str(workspace))
            self.assertTrue(service.purge_ephemeral('eval'))
            self.assertEqual(service.list_including_removed(), [])

    def test_reports_registered_workspace_path_availability(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / 'project'
            workspace.mkdir()
            service = WorkspaceService(store=InMemoryWorkspaceRepository(), allowed_roots=(str(root),))
            service.register(workspace_id='project', root_path=str(workspace))
            self.assertTrue(service.is_available('project'))
            workspace.rmdir()
            self.assertFalse(service.is_available('project'))

class RepositoryToolTests(unittest.TestCase):

    def test_find_search_and_line_read_use_live_workspace(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / 'src' / 'service.py'
            source.parent.mkdir()
            source.write_text('first = 1\nclass WorkspaceService:\n    pass\nlast = 4\n', encoding='utf-8')
            registry = ToolRegistry()
            register_repository_tools(registry)
            context = ToolExecutionContext(conversation_id='session', workspace_id='workspace', workspace_root=str(root))
            found = registry.execute(ToolCall(name='repo.find_files', arguments={'query': 'service.py'}), context=context)
            searched = registry.execute(ToolCall(name='repo.search_code', arguments={'query': 'WorkspaceService'}), context=context)
            read = registry.execute(ToolCall(name='repo.read_file', arguments={'path': 'src/service.py', 'start_line': 2, 'end_line': 3, 'max_chars': 100}), context=context)
            self.assertEqual(found.result['matches'], ['src/service.py'])
            self.assertEqual(searched.result['matches'][0]['line'], 2)
            self.assertEqual(read.result['start_line'], 2)
            self.assertEqual(read.result['end_line'], 3)
            self.assertIn('WorkspaceService', read.result['content'])
            self.assertEqual(len(read.result['content_hash']), 64)
            source.write_text('UPDATED = True\n', encoding='utf-8')
            latest = registry.execute(ToolCall(name='repo.read_file', arguments={'path': 'src/service.py'}), context=context)
            self.assertIn('UPDATED', latest.result['content'])

    def test_rejects_sensitive_binary_large_and_symlink_escape(self) -> None:
        with TemporaryDirectory() as temp_dir, TemporaryDirectory() as outside_dir:
            root = Path(temp_dir)
            (root / '.env').write_text('SECRET=value', encoding='utf-8')
            (root / 'binary.dat').write_bytes(b'\x00binary')
            outside = Path(outside_dir) / 'secret.txt'
            outside.write_text('secret', encoding='utf-8')
            (root / 'link.txt').symlink_to(outside)
            registry = ToolRegistry()
            register_repository_tools(registry)
            context = ToolExecutionContext('session', 'workspace', str(root))
            for path in ('.env', 'binary.dat', 'link.txt'):
                result = registry.execute(ToolCall(name='repo.read_file', arguments={'path': path}), context=context)
                self.assertFalse(result.ok, path)

    def test_list_files_skips_ignored_directories_and_symlink_escapes(self) -> None:
        with TemporaryDirectory() as temp_dir, TemporaryDirectory() as outside_dir:
            root = Path(temp_dir)
            (root / 'README.md').write_text('# Demo\n', encoding='utf-8')
            ignored = root / '.venv-backup' / 'bin'
            ignored.mkdir(parents=True)
            (ignored / 'python').symlink_to(Path(outside_dir) / 'python')
            outside = Path(outside_dir) / 'secret.txt'
            outside.write_text('secret', encoding='utf-8')
            (root / 'escape-link.txt').symlink_to(outside)
            registry = ToolRegistry()
            register_repository_tools(registry)
            context = ToolExecutionContext('session', 'workspace', str(root))
            result = registry.execute(ToolCall(name='repo.list_files', arguments={}), context=context)
        self.assertTrue(result.ok)
        self.assertEqual(result.result['files'], ['README.md'])
        self.assertFalse(result.result['truncated'])

    def test_search_falls_back_when_ripgrep_is_unavailable(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / 'app.xyz').write_text('needle = 1\n', encoding='utf-8')
            registry = ToolRegistry()
            register_repository_tools(registry)
            context = ToolExecutionContext('session', 'workspace', str(root))
            with patch('ai_agent_platform.tools.repository.shutil.which', return_value=None):
                result = registry.execute(ToolCall(name='repo.search_code', arguments={'query': 'needle'}), context=context)
            self.assertTrue(result.ok)
            self.assertEqual(result.result['engine'], 'python')
            self.assertEqual(result.result['matches'][0]['path'], 'app.xyz')

    def test_glob_filters_before_truncation_and_supports_globstar_and_braces(self) -> None:
        from ai_agent_platform.cogent.tools import CogentToolAdapter
        from ai_agent_platform.integrations.permissions import ToolUseContext

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            # Create >1,200 files so unfiltered listing exceeds max_results and output cap.
            for folder_idx in range(25):
                folder = root / f'aa_bulk_{folder_idx:02d}'
                folder.mkdir()
                for file_idx in range(50):
                    (folder / f'item_{file_idx:02d}.txt').write_text('bulk\n', encoding='utf-8')
            (root / 'src' / '_pytest').mkdir(parents=True)
            (root / 'src' / '_pytest' / 'logging.py').write_text('def clear(): pass\n', encoding='utf-8')
            (root / 'test_requests.py').write_text('def test_root(): pass\n', encoding='utf-8')
            (root / 'tests' / 'sub').mkdir(parents=True)
            (root / 'tests' / 'test_blueprints.py').write_text('def test_bp(): pass\n', encoding='utf-8')
            (root / 'tests' / 'sub' / 'extra_blueprint.py').write_text('pass\n', encoding='utf-8')
            (root / 'pyproject.toml').write_text('[project]\n', encoding='utf-8')
            (root / 'tox.ini').write_text('[tox]\n', encoding='utf-8')
            (root / 'examples' / 'celery').mkdir(parents=True)
            (root / 'examples' / 'celery' / 'pyproject.toml').write_text('[project]\n', encoding='utf-8')

            registry = ToolRegistry()
            register_repository_tools(registry)
            adapter = CogentToolAdapter(registry)
            context = ToolUseContext(
                run_id='run_glob',
                conversation_id='sess_glob',
                workspace_id='ws_glob',
                workspace_root=str(root),
            )

            call_seq = 0

            def run_glob(**args):
                nonlocal call_seq
                call_seq += 1
                prepared = adapter.prepare(ToolCall('Glob', args, f'call_glob_{call_seq}'), context=context)
                return adapter.execute(prepared, context)

            exact = run_glob(pattern='src/_pytest/logging.py')
            self.assertTrue(exact.ok)
            self.assertEqual(exact.result['files'], ['src/_pytest/logging.py'])
            self.assertEqual(exact.result['count'], 1)

            for path in ('src/_pytest', 'src/./_pytest', 'src//_pytest'):
                with self.subTest(path=path):
                    result = run_glob(path=path, pattern='logging.py')
                    self.assertTrue(result.ok, result.error)
                    self.assertEqual(result.result['files'], ['src/_pytest/logging.py'])

            globstar_root = run_glob(pattern='**/test*.py')
            self.assertTrue(globstar_root.ok)
            self.assertIn('test_requests.py', globstar_root.result['files'])
            self.assertIn('tests/test_blueprints.py', globstar_root.result['files'])

            nested_zero = run_glob(pattern='tests/**/*blueprint*')
            self.assertTrue(nested_zero.ok)
            self.assertEqual(
                sorted(nested_zero.result['files']),
                ['tests/sub/extra_blueprint.py', 'tests/test_blueprints.py'],
            )

            braces = run_glob(pattern='{pyproject.toml,setup.cfg,tox.ini,setup.py}')
            self.assertTrue(braces.ok)
            self.assertEqual(sorted(braces.result['files']), ['pyproject.toml', 'tox.ini'])

            # Star pattern still matches nested files (required by offline_model.py).
            star_toml = run_glob(pattern='*.toml')
            self.assertTrue(star_toml.ok)
            self.assertEqual(
                sorted(star_toml.result['files']),
                ['examples/celery/pyproject.toml', 'pyproject.toml'],
            )

            # Even when output exceeds max_output_chars, structured files list is preserved.
            oversized = run_glob(pattern='**/*', max_results=5000)
            self.assertTrue(oversized.ok)
            self.assertIsInstance(oversized.result['files'], list)
            self.assertGreater(len(oversized.result['files']), 0)
            self.assertEqual(oversized.result['count'], len(oversized.result['files']))
            self.assertTrue(oversized.result['truncated'])

    def test_grep_passes_include_and_uses_regex_phrase_matching(self) -> None:
        from ai_agent_platform.cogent.tools import CogentToolAdapter
        from ai_agent_platform.integrations.permissions import ToolUseContext

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / 'CHANGES.rst').write_text(
                ''.join(f'- Mention Blueprint release note {i}\n' for i in range(150)),
                encoding='utf-8',
            )
            (root / 'src' / 'flask').mkdir(parents=True)
            (root / 'src' / 'flask' / 'blueprints.py').write_text(
                'class Blueprint:\n    pass\n',
                encoding='utf-8',
            )
            (root / 'tests').mkdir()
            (root / 'tests' / 'conftest.py').write_text(
                ''.join(f'# may not be relevant {i}\n' for i in range(150)),
                encoding='utf-8',
            )
            (root / 'tests' / 'test_blueprints.py').write_text(
                'def test_dot():\n    raise ValueError("\'name\' may not contain a dot.")\n',
                encoding='utf-8',
            )

            registry = ToolRegistry()
            register_repository_tools(registry)
            adapter = CogentToolAdapter(registry)
            context = ToolUseContext(
                run_id='run_grep',
                conversation_id='sess_grep',
                workspace_id='ws_grep',
                workspace_root=str(root),
            )

            call_seq = 0

            def run_grep(**args):
                nonlocal call_seq
                call_seq += 1
                prepared = adapter.prepare(ToolCall('Grep', args, f'call_grep_{call_seq}'), context=context)
                return adapter.execute(prepared, context)

            for force_python in (False, True):
                patcher = (
                    patch('ai_agent_platform.tools.repository.shutil.which', return_value=None)
                    if force_python
                    else patch('ai_agent_platform.tools.repository.shutil.which', wraps=__import__('shutil').which)
                )
                with patcher:
                    cls_res = run_grep(pattern='class Blueprint', include='*.py')
                    self.assertTrue(cls_res.ok)
                    self.assertEqual(
                        [m['path'] for m in cls_res.result['matches']],
                        ['src/flask/blueprints.py'],
                    )
                    phrase_res = run_grep(pattern='may not contain a dot', path='tests')
                    self.assertTrue(phrase_res.ok)
                    self.assertEqual(
                        [m['path'] for m in phrase_res.result['matches']],
                        ['tests/test_blueprints.py'],
                    )

    def test_grep_scoped_include_and_ignored_directories(self) -> None:
        import shutil

        from ai_agent_platform.cogent.tools import CogentToolAdapter
        from ai_agent_platform.integrations.permissions import ToolUseContext

        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('src/core/mod.py', 'src/build/core/output.py', 'build/generated.py', 'notes.md'):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('needle', encoding='utf-8')
            engines = [('python', None)]
            if binary := shutil.which('rg'):
                engines.append(('rg', binary))
            for engine, executable in engines:
                registry = ToolRegistry()
                register_repository_tools(registry)
                adapter = CogentToolAdapter(registry)
                ctx = ToolUseContext(run_id='grep', conversation_id='chat', workspace_id='ws', workspace_root=folder)
                for path, include in (('src', 'core/*.py'), ('src', 'src/core/*.py'), ('.', '*.py')):
                    with self.subTest(engine=engine, path=path, include=include), patch(
                        'ai_agent_platform.tools.repository.shutil.which', return_value=executable
                    ):
                        call = ToolCall('Grep', {'path': path, 'pattern': 'needle', 'include': include},
                                        f'{engine}:{path}:{include}')
                        result = adapter.execute(adapter.prepare(call, context=ctx), ctx)
                        self.assertTrue(result.ok, result.error)
                        self.assertEqual(result.result['engine'], engine)
                        self.assertEqual([m['path'] for m in result.result['matches']], ['src/core/mod.py'])

    def test_read_file_cursor_round_trips_partial_lines_and_registry_truncation(self) -> None:
        from ai_agent_platform.cogent.tools import CogentToolAdapter
        from ai_agent_platform.integrations.permissions import ToolUseContext

        with TemporaryDirectory() as folder:
            root = Path(folder)
            # The first page ends inside CRLF. Escaped characters on later pages
            # exceed the registry's JSON budget before reaching the file read cap.
            content = '甲' * 49999 + '\r\n' + '"\t' * 60000 + '\n尾'
            (root / 'data.txt').write_bytes(content.encode())
            registry = ToolRegistry()
            register_repository_tools(registry)
            adapter = CogentToolAdapter(registry)
            ctx = ToolUseContext(run_id='read', conversation_id='chat', workspace_id='ws', workspace_root=folder)
            pieces = []
            start = 0
            registry_truncated = False
            while start < len(content):
                args = {'file_path': 'data.txt', 'limit': 2}
                if start:
                    args['char_offset'] = start
                call = ToolCall('ReadFile', args, f'read-{start}')
                result = adapter.execute(adapter.prepare(call, context=ctx), ctx)
                self.assertTrue(result.ok, result.error)
                page = result.result
                self.assertEqual(page['start_char'], start)
                self.assertTrue(page['content'])
                pieces.append(page['content'])
                start += len(page['content'])
                self.assertEqual(page['next_char_offset'], start if start < len(content) else None)
                registry_truncated |= result.output_truncated
            self.assertTrue(registry_truncated)
            self.assertEqual(''.join(pieces), content)

    def test_read_file_large_source_and_structured_truncation(self) -> None:
        from ai_agent_platform.cogent.tools import CogentToolAdapter
        from ai_agent_platform.integrations.permissions import ToolUseContext
        from ai_agent_platform.integrations.tools import _truncate_output

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            lines = [f'line_{i:04d} = "value_{i:04d}_padding_text"\n' for i in range(1, 701)]
            (root / 'models.py').write_text(''.join(lines), encoding='utf-8')
            registry = ToolRegistry()
            register_repository_tools(registry)
            adapter = CogentToolAdapter(registry)
            context = ToolUseContext(
                run_id='run_read',
                conversation_id='sess_read',
                workspace_id='ws_read',
                workspace_root=str(root),
            )
            prepared = adapter.prepare(
                ToolCall('ReadFile', {'file_path': 'models.py'}, 'call_read'),
                context=context,
            )
            result = adapter.execute(prepared, context)
            self.assertTrue(result.ok)
            self.assertFalse(result.output_truncated)
            self.assertEqual(result.result['path'], 'models.py')
            self.assertEqual(result.result['total_lines'], 700)
            self.assertEqual(result.result['end_line'], 700)
            self.assertFalse(result.result['truncated'])
            self.assertIn('line_0700', result.result['content'])
            self.assertEqual(len(result.result['content_hash']), 64)

            # Forced structured truncation preserves path, content_hash, content prefix, and accurate end_line.
            truncated_payload, was_truncated = _truncate_output(result.result, max_chars=500)
            self.assertTrue(was_truncated)
            self.assertTrue(truncated_payload['truncated'])
            self.assertEqual(truncated_payload['path'], 'models.py')
            self.assertEqual(truncated_payload['content_hash'], result.result['content_hash'])
            self.assertIsInstance(truncated_payload['content'], str)
            self.assertGreater(len(truncated_payload['content']), 0)
            self.assertLess(truncated_payload['end_line'], 700)
            self.assertEqual(
                truncated_payload['end_line'],
                truncated_payload['start_line'] + max(0, len(truncated_payload['content'].splitlines()) - 1),
            )

class ProjectInstructionTests(unittest.TestCase):

    def test_nested_cogent_and_agents_multi_directory_scopes(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / 'AGENTS.md').write_text('root rules', encoding='utf-8')
            backend = root / 'backend'
            frontend = root / 'frontend'
            backend.mkdir()
            frontend.mkdir()
            (backend / 'AGENTS.md').write_text('backend rules', encoding='utf-8')
            (backend / 'AGENTS.override.md').write_text('backend override', encoding='utf-8')
            (frontend / 'AGENTS.md').write_text('frontend rules', encoding='utf-8')
            (backend / 'app.py').write_text('', encoding='utf-8')
            (frontend / 'app.js').write_text('', encoding='utf-8')
            sources = load_project_instructions(workspace_root=str(root), focus_files=['backend/app.py', 'frontend/app.js'], max_chars=16000)
            self.assertEqual([source.path for source in sources], ['AGENTS.md', 'backend/AGENTS.md', 'frontend/AGENTS.md'])
            self.assertNotIn('backend override', [source.text for source in sources])
            self.assertIn('backend', sources[1].reason)
            self.assertIn('frontend', sources[2].reason)

    def test_instruction_budget_is_enforced(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / 'AGENTS.md').write_text('x' * 200, encoding='utf-8')
            sources = load_project_instructions(workspace_root=str(root), focus_files=[], max_chars=32)
            self.assertEqual(sum((len(item.text) for item in sources)), 32)
            self.assertTrue(sources[0].truncated)

    def test_working_directory_chain_and_local_override_are_loaded(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            module = root / 'backend' / 'payments'
            module.mkdir(parents=True)
            (root / 'COGENT.md').write_text('root cogent', encoding='utf-8')
            (root / 'backend' / 'AGENTS.md').write_text('backend agents', encoding='utf-8')
            (module / '.cogent').mkdir()
            (module / '.cogent' / 'COGENT.md').write_text('payment cogent', encoding='utf-8')
            (module / 'COGENT.local.md').write_text('local payment override', encoding='utf-8')

            sources = load_project_instructions(
                workspace_root=str(root), work_dir=str(module),
                focus_files=[], max_chars=16_000)

            self.assertEqual([item.path for item in sources], [
                'COGENT.md', 'backend/AGENTS.md',
                'backend/payments/.cogent/COGENT.md',
                'backend/payments/COGENT.local.md',
            ])
            self.assertEqual(sources[-1].text, 'local payment override')
