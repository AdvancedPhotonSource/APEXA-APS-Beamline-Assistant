"""The runtime must never open the git-tracked knowledge_base/chroma_db in place.

ChromaDB writes to its sqlite during ordinary queries; opening the shipped copy
gives every host local changes that block `git pull`. The runtime opens a
per-user copy instead. No real chromadb or embedder is needed here.
"""
import shutil
import sys
from types import SimpleNamespace

import apexa_knowledge_service as service


def _shipped(tmp_path):
    kb = tmp_path / 'repo' / 'knowledge_base'
    db = kb / 'chroma_db'
    (db / 'seg').mkdir(parents=True)
    (db / 'chroma.sqlite3').write_bytes(b'shipped-sqlite')
    (db / 'seg' / 'data_level0.bin').write_bytes(b'hnsw')
    return kb, db


def _no_tmp_dirs(root):
    return not [p for p in root.iterdir() if p.name.startswith('.tmp-')]


def test_runtime_opens_private_copy_and_never_the_shipped_index(monkeypatch, tmp_path):
    kb, db = _shipped(tmp_path)
    runtime = tmp_path / 'runtime'
    monkeypatch.delenv('APEXA_CHROMA_PATH', raising=False)
    monkeypatch.setenv('APEXA_KB_RUNTIME_DIR', str(runtime))
    path = service._resolve_chroma_path(kb)
    assert path.parent == runtime and path != db
    assert (path / 'chroma.sqlite3').read_bytes() == b'shipped-sqlite'
    assert (path / 'seg' / 'data_level0.bin').read_bytes() == b'hnsw'
    # Writes to the copy (as ChromaDB does on query) leave the shipped file alone.
    (path / 'chroma.sqlite3').write_bytes(b'mutated-by-chroma')
    assert (db / 'chroma.sqlite3').read_bytes() == b'shipped-sqlite'
    # Reused, not re-copied, while the shipped index is unchanged.
    assert service._resolve_chroma_path(kb) == path
    assert (path / 'chroma.sqlite3').read_bytes() == b'mutated-by-chroma'
    assert _no_tmp_dirs(runtime)


def test_copy_refreshes_when_shipped_index_or_manifest_changes(monkeypatch, tmp_path):
    kb, db = _shipped(tmp_path)
    monkeypatch.delenv('APEXA_CHROMA_PATH', raising=False)
    monkeypatch.setenv('APEXA_KB_RUNTIME_DIR', str(tmp_path / 'runtime'))
    first = service._resolve_chroma_path(kb)
    (db / 'chroma.sqlite3').write_bytes(b'reindexed-sqlite-longer')
    second = service._resolve_chroma_path(kb)
    assert second != first
    assert (second / 'chroma.sqlite3').read_bytes() == b'reindexed-sqlite-longer'
    (kb / 'data').mkdir()
    (kb / 'data' / 'hedm_knowledge-active.json').write_text('{"collection_name": "g2"}')
    assert service._resolve_chroma_path(kb) not in (first, second)


def test_concurrent_copy_race_uses_the_winner(monkeypatch, tmp_path):
    _, db = _shipped(tmp_path)
    runtime = tmp_path / 'runtime'
    monkeypatch.setenv('APEXA_KB_RUNTIME_DIR', str(runtime))
    real_rename = service.os.rename

    def racing_rename(src, dst):
        shutil.copytree(src, dst)          # another process finishes first
        return real_rename(src, dst)       # raises: dst exists, non-empty
    monkeypatch.setattr(service.os, 'rename', racing_rename)
    path = service.runtime_chroma_path(db)
    assert (path / 'chroma.sqlite3').read_bytes() == b'shipped-sqlite'
    assert _no_tmp_dirs(runtime)


def test_explicit_chroma_path_is_opened_as_is(monkeypatch, tmp_path):
    kb, _ = _shipped(tmp_path)
    monkeypatch.setenv('APEXA_CHROMA_PATH', str(tmp_path / 'mine'))
    assert service._resolve_chroma_path(kb) == tmp_path / 'mine'


def test_copy_failure_falls_back_to_shipped_index(monkeypatch, tmp_path, capsys):
    kb, db = _shipped(tmp_path)
    monkeypatch.delenv('APEXA_CHROMA_PATH', raising=False)

    def fail(*a, **k):
        raise OSError('read-only home')
    monkeypatch.setattr(service, 'runtime_chroma_path', fail)
    assert service._resolve_chroma_path(kb) == db
    assert 'opening the shipped index in place' in capsys.readouterr().err


def test_get_knowledge_base_opens_runtime_copy(monkeypatch, tmp_path):
    from knowledge_base import lifecycle
    import apexa_model_policy
    kb, _ = _shipped(tmp_path)
    runtime = tmp_path / 'runtime'
    monkeypatch.delenv('APEXA_CHROMA_PATH', raising=False)
    monkeypatch.setenv('APEXA_KB_RUNTIME_DIR', str(runtime))
    real_resolve = service._resolve_chroma_path
    monkeypatch.setattr(service, '_resolve_chroma_path', lambda _kb: real_resolve(kb))
    opened = []

    def open_database(*, path):
        opened.append(path)
        return object()
    monkeypatch.setattr(service, '_knowledge_base', None)
    monkeypatch.setattr(service, '_apply_offline_hf_env', lambda: True)
    monkeypatch.setitem(sys.modules, 'chromadb', SimpleNamespace(PersistentClient=open_database))
    monkeypatch.setitem(sys.modules, 'sentence_transformers', SimpleNamespace(SentenceTransformer=object))
    monkeypatch.setattr(apexa_model_policy, 'assert_allowed', lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, 'load_embedder', lambda *a, **k: (object(), {'model': 'fixture'}))
    result = service.get_knowledge_base()
    assert result['available'], result
    assert len(opened) == 1 and service.Path(opened[0]).parent == runtime
