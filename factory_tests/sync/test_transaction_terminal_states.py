"""提交后取消（cancelled）与无变更（no_op）两个同步事务终态。"""

import argparse
import json
import re

import pytest

from git_repo_support import install_fake_md_kx
from repo_persistence.context import common_state_dir
from repo_persistence.transaction_store import (
    SYNC_TRANSACTION_DIR,
    FileTransaction,
    fingerprint,
    open_transactions,
    state_transaction,
)
from repo_services.sync import context as ctx
from repo_services.sync.apply import cmd_apply
from repo_services.sync.transaction import cmd_transaction
from test_repo_sync import env, _git, _commit_consumer_baseline


def _prepare(env, tmp_path, monkeypatch):
    install_fake_md_kx(tmp_path, monkeypatch)
    _commit_consumer_baseline(env['consumer'])
    return argparse.Namespace(sync=env['sync'], skip_tests=True, decisions={})


def _apply_args(sync):
    return argparse.Namespace(sync=sync, skip_tests=True, decisions={})


def _cancel_args(sync, confirmed):
    return argparse.Namespace(sync=sync, action='cancel', confirm_post_commit=confirmed)


def _commit_and_revert(consumer):
    _git(consumer, 'add', '-A')
    _git(consumer, 'commit', '-m', 'sync')
    sync_sha = _git(consumer, 'rev-parse', 'HEAD').stdout.strip()
    _git(consumer, 'revert', '--no-edit', 'HEAD')
    assert not _git(consumer, 'status', '--porcelain').stdout.strip()
    return sync_sha


def test_cancel_post_commit_reaches_terminal_and_unblocks_next_apply(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    consumer = env['consumer']
    baseline_state = env['state_file'].read_bytes()
    assert cmd_apply(args) == 0
    tx = state_transaction(consumer, SYNC_TRANSACTION_DIR)
    assert tx.read()['status'] == 'applied'
    after = tx.read()['after']
    state_after = tx.read()['state_after']

    sync_sha = _commit_and_revert(consumer)
    env['state_file'].write_bytes(baseline_state)

    with pytest.raises(ctx.SyncError, match='--confirm-post-commit'):
        cmd_transaction(_cancel_args(env['sync'], False))
    assert tx.read()['status'] == 'applied'

    assert cmd_transaction(_cancel_args(env['sync'], True)) == 0
    data = tx.read()
    assert data['status'] == 'cancelled'
    assert data['cancelled_commit'] == sync_sha
    assert re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$', data['cancelled_at'])
    assert data['after'] == after and data['state_after'] == state_after
    assert (tx.backup / '__state__' / 'sync_state.json').exists()
    assert open_transactions(consumer) == []
    assert cmd_apply(_apply_args(env['sync'])) == 0
    assert tx.read()['status'] == 'applied'


def test_cancel_post_commit_rejects_when_common_state_not_restored(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    consumer = env['consumer']
    assert cmd_apply(args) == 0
    _commit_and_revert(consumer)
    tx = state_transaction(consumer, SYNC_TRANSACTION_DIR)
    assert tx.read()['status'] == 'applied'
    assert (common_state_dir(consumer) / 'sync_state.json').read_bytes() != (tx.backup / '__state__' / 'sync_state.json').read_bytes()

    with pytest.raises(ctx.SyncError, match='未恢复'):
        cmd_transaction(_cancel_args(env['sync'], True))
    assert tx.read()['status'] == 'applied'


def test_no_op_sync_does_not_require_commit_or_accept(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    consumer = env['consumer']
    from repo_services.sync import transaction as module
    monkeypatch.setattr(module, 'run_contract_tests', lambda root: True)

    assert cmd_apply(args) == 0
    _git(consumer, 'add', '-A')
    _git(consumer, 'commit', '-m', 'sync')
    assert cmd_transaction(argparse.Namespace(sync=env['sync'], action='accept')) == 0
    tx = state_transaction(consumer, SYNC_TRANSACTION_DIR)
    assert tx.read()['status'] == 'accepted'

    assert cmd_apply(args) == 0
    assert tx.read()['status'] == 'no_op'
    assert not _git(consumer, 'status', '--porcelain').stdout.strip()
    assert open_transactions(consumer) == []
    assert cmd_apply(_apply_args(env['sync'])) == 0


# --- Issue #109：journal 未校验不可驱动删除/重置 ---

def _make_txn(tmp_path, journal):
    root = tmp_path / 'repo'
    root.mkdir(parents=True, exist_ok=True)
    backup_root = tmp_path / 'backup'
    txn_dir = backup_root / SYNC_TRANSACTION_DIR
    txn_dir.mkdir(parents=True, exist_ok=True)
    (txn_dir / 'transaction.json').write_text(json.dumps(journal), encoding='utf-8')
    return FileTransaction(root, SYNC_TRANSACTION_DIR, backup_root=backup_root), root


def test_rollback_rejects_traversal_and_absolute_journal_paths(tmp_path):
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep\n', encoding='utf-8')
    for bad_name in ('../victim.txt', str(victim), ':(top)victim.txt', '.'):
        txn, _root = _make_txn(tmp_path, {
            'version': 1, 'status': 'applying',
            'paths': {bad_name: False}, 'state_paths': {}, 'absent_parents': [],
        })
        with pytest.raises(ValueError, match='路径非法'):
            txn.rollback(automatic=True)
        assert victim.is_file()
        assert txn.read()['status'] == 'applying'


def test_rollback_rejects_injected_base_head(tmp_path):
    txn, root = _make_txn(tmp_path, {
        'version': 1, 'status': 'applying', 'base_head': '--hard',
        'paths': {'a.txt': False}, 'state_paths': {}, 'absent_parents': [],
    })
    (root / 'a.txt').write_text('keep\n', encoding='utf-8')
    with pytest.raises(ValueError, match='base_head'):
        txn.rollback(automatic=True)
    assert (root / 'a.txt').is_file()


def test_rollback_rejects_parent_symlink_asset(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    escaped = outside / 'escaped.txt'
    escaped.write_text('keep\n', encoding='utf-8')
    txn, root = _make_txn(tmp_path, {
        'version': 1, 'status': 'applying',
        'paths': {'link/escaped.txt': False}, 'state_paths': {}, 'absent_parents': [],
    })
    (root / 'link').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='软链'):
        txn.rollback(automatic=True)
    assert escaped.is_file()
    assert escaped.read_text(encoding='utf-8') == 'keep\n'


def test_fingerprint_rejects_traversal_names(tmp_path):
    with pytest.raises(ValueError, match='路径非法'):
        fingerprint(tmp_path, ['../victim.txt'], ())


def test_begin_rejects_traversal_in_paths_and_state_paths_before_snapshot(tmp_path):
    """审阅 #7：FileTransaction.begin 入口校验 paths 与 state_paths，拒绝穿越且不落盘快照。"""
    root = tmp_path / 'repo'
    root.mkdir()
    outside = tmp_path / 'outside.txt'
    outside.write_text('secret\n', encoding='utf-8')
    txn = FileTransaction(root, 'txn', backup_root=tmp_path / 'backups')

    with pytest.raises(ValueError, match='路径非法'):
        txn.begin(['../outside.txt'])
    assert not txn.backup.exists()

    with pytest.raises(ValueError, match='路径非法'):
        txn.begin(['ok.txt'], state_paths=['../outside.txt'])
    assert not txn.backup.exists()


def test_rollback_does_not_rmdir_symlinked_absent_parent(tmp_path):
    """审阅 #7：rollback 清理 absent_parents 时不跟随软链删除目标空目录。"""
    outside_empty = tmp_path / 'outside_empty'
    outside_empty.mkdir()
    txn, root = _make_txn(tmp_path, {
        'version': 1, 'status': 'applying',
        'paths': {}, 'state_paths': {}, 'absent_parents': ['ghost_dir'],
    })
    (root / 'ghost_dir').symlink_to(outside_empty, target_is_directory=True)
    txn.rollback(automatic=True)
    assert outside_empty.is_dir()
    assert (root / 'ghost_dir').is_symlink()
