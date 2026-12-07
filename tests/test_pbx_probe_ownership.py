"""Probe journals survive worker death without reaping a live worker's IDs."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "admin_ui" / "backend"))

from services import pbx_probe_ownership as journal

CONNECTION = {"base_url": "http://pbx.invalid/ari", "username": "fixture", "ssl_verify": True, "password": "not-persisted"}
RESOURCE = "bridges/aava-media-probe-" + "a" * 32


@pytest.fixture(autouse=True)
def private_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))


def test_live_owner_is_not_recovered_and_cleanup_blocks_new_probes():
    owner = journal.create((RESOURCE,), None, CONNECTION)
    try:
        assert journal.recover(CONNECTION) == []
        owner.cleaning()
        with pytest.raises(journal.ProbeOwnershipBusy, match="Another worker"):
            journal.recover(CONNECTION)
    finally:
        owner.finish(set(), set())


def test_recovery_preserves_uncertain_effect_and_never_persists_credentials():
    owner = journal.create((RESOURCE,), None, CONNECTION)
    owner.creating(RESOURCE)
    path = owner.path
    owner.close()  # Process exit releases the flock, but not the journal.
    assert path.stat().st_mode & 0o777 == 0o600
    assert CONNECTION["password"] not in path.read_text()
    recovered, = journal.recover(CONNECTION)
    assert recovered.data["uncertain"] == [RESOURCE]
    assert recovered.data["phase"] == "cleanup"
    recovered.finish({RESOURCE}, {RESOURCE})
    assert path.exists()
    recovered, = journal.recover(CONNECTION)
    recovered.finish(set(), set())
    assert not path.exists()
    assert not path.with_suffix(".lock").exists()


def test_target_mismatch_preserves_journal_and_releases_recovery_lock():
    owner = journal.create((RESOURCE,), None, CONNECTION)
    path = owner.path
    owner.close()
    with pytest.raises(journal.ProbeOwnershipBusy, match="original PBX"):
        journal.recover({**CONNECTION, "base_url": "http://other.invalid/ari"})
    assert path.exists()
    recovered, = journal.recover(CONNECTION)
    recovered.finish(set(), set())


def test_finish_uses_original_directory_when_configuration_changes(tmp_path, monkeypatch):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    original = owner.path.parent
    observed = []
    sync = journal._sync_directory
    monkeypatch.setattr(journal, "_sync_directory", lambda root: (observed.append(root), sync(root))[1])
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path / "new-root"))
    owner.finish(set(), set())
    assert observed[-1] == original
    assert all(path == original or path in original.parents for path in observed)
    assert not (tmp_path / "new-root").exists()


def test_failed_initial_write_leaves_no_unowned_record_or_lock(monkeypatch):
    write = journal._write
    def failed_after_replace(path, data):
        write(path, data)
        raise OSError("fixture fsync failure")
    monkeypatch.setattr(journal, "_write", failed_after_replace)
    with pytest.raises(OSError, match="fsync"):
        journal.create((RESOURCE,), None, CONNECTION)
    assert not list(journal._root().glob("*.json"))
    assert list(journal._root().glob("*.lock")) == [journal._root() / ".lock"]


def test_failed_finish_preserves_original_record_for_recovery(monkeypatch):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    path = owner.path
    def unavailable(*args):
        raise OSError("fixture storage unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", unavailable)
        with pytest.raises(OSError):
            owner.finish({RESOURCE}, {RESOURCE})
    assert owner.fd is not None
    owner.close()  # Simulate process exit; the persisted preimage remains recoverable.
    recovered, = journal.recover(CONNECTION)
    assert recovered.path == path
    recovered.finish(set(), set())


def test_killed_worker_record_is_recovered_with_same_generation():
    code = (
        "from services import pbx_probe_ownership as j; import time; "
        f"o=j.create(({RESOURCE!r},),None,{CONNECTION!r}); "
        f"o.creating({RESOURCE!r}); print(o.path,flush=True); time.sleep(30)"
    )
    env = dict(os.environ)
    backend = str(Path(__file__).resolve().parents[1] / "admin_ui" / "backend")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (backend, env.get("PYTHONPATH"))))
    worker = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        path = Path(worker.stdout.readline().strip())
        generation = json.loads(path.read_text())["generation"]
        assert journal.recover(CONNECTION) == []
    finally:
        worker.kill()
        worker.wait(timeout=5)
        worker.stdout.close()
    owner, = journal.recover(CONNECTION)
    assert owner.data["generation"] == generation
    assert owner.data["uncertain"] == [RESOURCE]
    owner.finish(set(), set())


def test_corrupt_resource_record_cannot_be_used_for_arbitrary_ari_cleanup():
    owner = journal.create((RESOURCE,), None, CONNECTION)
    path = owner.path
    owner.close()
    data = json.loads(path.read_text())
    data["resources"] = ["channels/unrelated-real-call"]
    path.write_text(json.dumps(data))
    with pytest.raises(journal.ProbeOwnershipBusy, match="invalid"):
        journal.recover(CONNECTION)
    assert path.exists()


@pytest.mark.parametrize("evidence", ["refused", "delete_ack", "terminal"])
def test_settlement_is_durable_before_absence_and_preserves_resource(evidence):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    owner.creating(RESOURCE)
    path = owner.path
    owner.settled(RESOURCE, evidence=evidence)
    owner.close()  # Crash after positive evidence, before GET absence.
    recovered, = journal.recover(CONNECTION)
    assert recovered.data[evidence] == [RESOURCE]
    assert recovered.data["resources"] == [RESOURCE]
    assert recovered.data["uncertain"] == []
    recovered.finish(set(), set())
    assert not path.exists()


def test_failed_settlement_write_does_not_clear_uncertainty_in_memory(monkeypatch):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    owner.creating(RESOURCE)
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            owner.settled(RESOURCE, evidence="delete_ack")
    assert owner.data["uncertain"] == [RESOURCE]
    owner.close()
    recovered, = journal.recover(CONNECTION)
    assert recovered.data["uncertain"] == [RESOURCE]
    recovered.finish(set(), set())


@pytest.mark.parametrize("evidence", ["delete_ack", "terminal"])
def test_finish_retries_positive_evidence_before_releasing_custody(monkeypatch, evidence):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    owner.creating(RESOURCE)
    path = owner.path
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", lambda *a: (_ for _ in ()).throw(OSError("fixture fsync")))
        with pytest.raises(OSError):
            owner.settled(RESOURCE, evidence=evidence)
    # Absence was not confirmed, so retain the resource and the recovered ACK.
    owner.finish({RESOURCE}, set())
    recovered, = journal.recover(CONNECTION)
    assert recovered.data[evidence] == [RESOURCE]
    assert recovered.data["uncertain"] == []
    recovered.finish(set(), set())
    assert not path.exists()


def test_new_journal_directory_is_durable_before_create_returns(monkeypatch):
    observed = []
    sync = journal._sync_directory
    monkeypatch.setattr(journal, "_sync_directory", lambda directory: (observed.append(directory), sync(directory))[1])
    owner = journal.create((RESOURCE,), None, CONNECTION)
    try:
        assert owner.path.parent.parent in observed
        assert owner.path.parent.parent.parent in observed
        assert observed.index(owner.path.parent.parent) < observed.index(owner.path.parent)
    finally:
        owner.finish(set(), set())


def test_failed_parent_sync_is_retried_even_when_directory_now_exists(monkeypatch, tmp_path):
    root = tmp_path / "fresh" / "nested"
    sync = journal._sync_directory
    failed = root.parent
    def reject_once(directory):
        if directory == failed:
            raise OSError("fixture fsync failed after mkdir")
        sync(directory)
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_sync_directory", reject_once)
        with pytest.raises(OSError):
            journal.durable_makedirs(root)
    assert root.exists()
    observed = []
    monkeypatch.setattr(journal, "_sync_directory", lambda path: (observed.append(path), sync(path))[1])
    journal.durable_makedirs(root)
    assert failed in observed


@pytest.mark.parametrize("evidence", ["delete_ack", "refused", "terminal"])
def test_failed_finish_retains_positive_evidence_and_flock(monkeypatch, evidence):
    owner = journal.create((RESOURCE,), None, CONNECTION)
    owner.creating(RESOURCE)
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", lambda *a: (_ for _ in ()).throw(OSError("fixture disk full")))
        with pytest.raises(OSError):
            owner.settled(RESOURCE, evidence=evidence)
        with pytest.raises(OSError):
            owner.finish({RESOURCE}, {RESOURCE})
        assert owner.fd is not None
        assert owner._pending_settlements == {RESOURCE: evidence}
    owner.finish({RESOURCE}, {RESOURCE})
    recovered, = journal.recover(CONNECTION)
    assert recovered.data["uncertain"] == []
    assert recovered.data[evidence] == [RESOURCE]
    recovered.finish(set(), set())
