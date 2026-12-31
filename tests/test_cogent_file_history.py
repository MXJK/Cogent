import hashlib
import subprocess

import pytest

from ai_agent_platform.cogent.filehistory.history import FileHistory, HistoryConflict
from ai_agent_platform.cogent.managed_files import ManagedFiles
from ai_agent_platform.integrations.execution_workspace import _patch_paths


@pytest.mark.parametrize('created', [True, False])
@pytest.mark.parametrize('name', ['empty.txt', 'empty file.txt', '空文件.txt'])
def test_empty_file_rewind_patch_changes_existence(tmp_path, created, name):
    before, after = ({}, {name: b''}) if created else ({name: b''}, {})
    history = FileHistory(str(tmp_path), 'empty')
    history.begin('run:empty', run_id='run', message_index=1, before=before)
    history.finish('run:empty', after=after)
    if created:
        (tmp_path / name).write_bytes(b'')
    preview = history.preview('run:empty', after)
    assert _patch_paths(preview['patch']) == {name}
    result = subprocess.run(['git', 'apply', '--no-index', '-'], cwd=tmp_path,
        input=preview['patch'], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / name).exists() is not created


def test_new_file_patch_header_is_not_treated_as_missing_header():
    assert _patch_paths('--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new\n') == {'new.txt'}


def test_durable_history_before_after_creation_deletion_and_conflicts(tmp_path):
    history = FileHistory(str(tmp_path), 'session')
    history.begin('run:1', run_id='run', message_index=3, before={'existing.py': b'before\n', 'deleted.py': b'gone\n'})
    history = FileHistory(str(tmp_path), 'session')
    history.finish('run:1', after={'existing.py': b'after\n', 'new.py': b'new'})
    snapshot = FileHistory(str(tmp_path), 'session').get_snapshots()[0]
    assert snapshot.message_index == 3
    assert snapshot.backups['new.py'].before is None
    assert snapshot.backups['deleted.py'].after is None
    preview = history.preview(snapshot.id, {'existing.py': b'after\n', 'new.py': b'new'})
    assert '+before' in preview['patch']
    assert '+gone' in preview['patch']
    assert '-new' in preview['patch']
    assert 'No newline' in preview['patch']
    with pytest.raises(HistoryConflict, match='outside the Agent'):
        history.preview(snapshot.id, {'existing.py': b'user edit', 'new.py': b'new'})
    history.finish('run:1', after={})
    assert len(history.get_snapshots()) == 1


def test_latest_hundred_snapshots_and_original_target_across_edits(tmp_path):
    history = FileHistory(str(tmp_path), 'session')
    for i in range(102):
        history.begin(str(i), run_id='run', message_index=i, before={'a': str(i).encode()})
        history.finish(str(i), after={'a': str(i+1).encode()})
    assert len(history.get_snapshots()) == 100
    assert history.get_snapshots()[0].id == '2'
    preview = history.preview('2', {'a': b'102'})
    assert preview['target_hashes']['a'] == hashlib.sha256(b'2').hexdigest()


def test_file_history_blobs_are_not_limited_to_eight_megabytes(tmp_path):
    large = b'x' * 8_000_001
    digest = hashlib.sha256(large).hexdigest()
    history = FileHistory(str(tmp_path), 'large-blob')

    history.begin('run:large', run_id='run', message_index=1, before={'large.bin': large})
    assert history.files.exists('blobs/' + digest)
    with pytest.raises(ValueError, match='exceeds its size limit'):
        history.files.read('blobs/' + digest)
    assert history._blob(digest) == large

    history.finish('run:large', after={'large.bin': large})
    assert history.get_snapshots()[0].backups == {}


def test_managed_files_refuse_symlinked_parent_and_traversal(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (workspace / '.cogent').symlink_to(outside, target_is_directory=True)
    managed = ManagedFiles(workspace / '.cogent' / 'memory')
    with pytest.raises(OSError):
        managed.write('test.md', b'data')
    assert not list(outside.iterdir())
    with pytest.raises(ValueError):
        ManagedFiles(workspace).write('../escape', b'no')


def test_record_diff_writes_blobs_only_for_changed_files_and_skips_noop(tmp_path):
    history = FileHistory(str(tmp_path), 'incremental')
    repo_files = {f'pkg/mod_{i:03d}.py': f'value = {i}\n'.encode() for i in range(120)}
    repo_hashes = {path: hashlib.sha256(raw).hexdigest() for path, raw in repo_files.items()}

    # Read-only operation with zero changes writes no blobs and no snapshot.
    result = history.record_diff(
        'run:noop',
        run_id='run',
        message_index=1,
        before=repo_files,
        after=repo_files,
        before_hashes=repo_hashes,
        after_hashes=repo_hashes,
    )
    assert result is None
    assert not history.get_snapshots()
    blobs_dir = history.files.root / 'blobs'
    assert not blobs_dir.exists()

    # Mutating 1 file out of 120 stores only 2 blobs (before + after), not 120.
    after_files = dict(repo_files)
    after_files['pkg/mod_042.py'] = b'value = 999\n'
    after_hashes = dict(repo_hashes)
    after_hashes['pkg/mod_042.py'] = hashlib.sha256(after_files['pkg/mod_042.py']).hexdigest()

    recorded = history.record_diff(
        'run:edit',
        run_id='run',
        message_index=2,
        before=repo_files,
        after=after_files,
        before_hashes=repo_hashes,
        after_hashes=after_hashes,
    )
    assert recorded == 'run:edit'
    blobs = sorted(p.name for p in blobs_dir.iterdir())
    assert len(blobs) == 2
    assert set(blobs) == {repo_hashes['pkg/mod_042.py'], after_hashes['pkg/mod_042.py']}

    # Rewind preview still restores the exact mutated file and detects conflicts.
    preview = history.preview('run:edit', after_files)
    assert list(preview['target_hashes']) == ['pkg/mod_042.py']
    assert '+value = 42' in preview['patch']
    assert '-value = 999' in preview['patch']
    tampered = dict(after_files)
    tampered['pkg/mod_042.py'] = b'user edit\n'
    with pytest.raises(HistoryConflict, match='outside the Agent'):
        history.preview('run:edit', tampered)
