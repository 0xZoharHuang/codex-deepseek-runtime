"""Keep the Windows Platform credential separate from model and Unix credentials."""
from types import SimpleNamespace

import pytest

from codex_deepseek import credentials, service


@pytest.fixture
def windows_store(monkeypatch):
    monkeypatch.setattr(credentials, 'sys', SimpleNamespace(platform='win32'))
    entries, reads = {}, []

    def read(target):
        reads.append(target)
        return entries.get(target)

    monkeypatch.setattr(credentials, '_read_windows_generic', read)
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'sk-synthetic-legacy-environment')
    return entries, reads


def test_windows_search_uses_only_current_account_generic_target(windows_store):
    entries, reads = windows_store
    entries[credentials.SERVICE] = b'sk-or-v1-synthetic-router-key'
    assert credentials.search_credential() is None
    entries[credentials.DEEPSEEK_PLATFORM_SERVICE] = b'sk-synthetic-platform-key'
    assert credentials.search_credential() == 'sk-synthetic-platform-key'
    assert credentials.credential() == 'sk-or-v1-synthetic-router-key'
    assert reads == ['ai.codex.deepseek.platform', 'ai.codex.deepseek.platform',
                     'ai.codex.deepseek.openrouter']


@pytest.mark.parametrize('blob', [
    b'sk-synthetic-platform-key\0',
    b'\xef\xbb\xbfsk-synthetic-platform-key',
    'sk-synthetic-platform-key'.encode('utf-16-le'),
    b'\xff\xfe' + 'sk-synthetic-platform-key\0'.encode('utf-16-le'),
])
def test_platform_credential_accepts_documented_writer_encodings(windows_store, blob):
    entries, _ = windows_store
    entries[credentials.DEEPSEEK_PLATFORM_SERVICE] = blob
    assert credentials.search_credential() == 'sk-synthetic-platform-key'


@pytest.mark.parametrize('blob', [b'', b'\xff\xfe\x00', b'sk-or-v1-synthetic-wrong-credential',
                                  b'sk-synthetic-sensitive\x00material'])
def test_present_invalid_platform_entry_fails_without_disclosing_value(windows_store, blob):
    entries, _ = windows_store
    entries[credentials.DEEPSEEK_PLATFORM_SERVICE] = blob
    with pytest.raises(ValueError, match=r'ai\.codex\.deepseek\.platform') as error:
        credentials.search_credential()
    assert 'synthetic' not in str(error.value)


def test_windows_service_identity_uses_one_search_snapshot_and_tracks_rotation(windows_store, tmp_path):
    entries, reads = windows_store
    catalog = tmp_path / 'catalog.json'
    catalog.write_text('{}', encoding='utf-8')
    name = credentials.DEEPSEEK_PLATFORM_SERVICE
    entries[name] = b'sk-synthetic-first'
    first = service.code_id(catalog)
    entries[name] = b'sk-synthetic-rotated'
    assert service.code_id(catalog, search_key='sk-synthetic-first') == first
    assert service.code_id(catalog) != first
    assert reads == [name, name]
