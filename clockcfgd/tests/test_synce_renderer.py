"""Unit tests for clockcfgd.synce_renderer helpers.

render() itself loads the synce.conf.j2 template that docker-clock installs at
/usr/share/sonic/templates/, which is not present in the wheel test
environment, so it is not exercised here (the SyncE reconciler tests cover the
render() call path with a stubbed renderer). These cover the pure helpers:
content_hash (no-op-restart detection), write_atomic (so esmcd never sees a
partial file), and the network_type CONFIG_DB -> esmc-config-format mapping.
"""

import os

from clockcfgd import synce_renderer as r


def test_content_hash_is_stable_and_distinguishing():
    assert r.content_hash('abc') == r.content_hash('abc')
    assert r.content_hash('abc') != r.content_hash('abd')


def test_write_atomic_writes_full_content(tmp_path):
    target = str(tmp_path / 'synce.conf')
    r.write_atomic('hello world\n', target)
    with open(target) as f:
        assert f.read() == 'hello world\n'


def test_write_atomic_overwrites_existing(tmp_path):
    target = tmp_path / 'synce.conf'
    target.write_text('old contents')
    r.write_atomic('new contents', str(target))
    assert target.read_text() == 'new contents'


def test_write_atomic_leaves_no_temp_files(tmp_path):
    target = str(tmp_path / 'synce.conf')
    r.write_atomic('data', target)
    leftovers = [n for n in os.listdir(str(tmp_path)) if n.startswith('.synce.conf.')]
    assert leftovers == []


def test_write_atomic_cleans_up_temp_on_failure(tmp_path):
    target = str(tmp_path / 'synce.conf')
    try:
        r.write_atomic(12345, target)  # non-str -> f.write() raises TypeError
        assert False, 'expected write_atomic to raise'
    except TypeError:
        pass
    assert not os.path.exists(target)
    leftovers = [n for n in os.listdir(str(tmp_path)) if n.startswith('.synce.conf.')]
    assert leftovers == []


# --- network_type CONFIG_DB ('1'/'2') -> esmc-config-format ('option-1/2') ---

def test_transform_clock_maps_network_type():
    assert r._transform_clock({'network_type': '1'})['network_type'] == 'option-1'
    assert r._transform_clock({'network_type': '2'})['network_type'] == 'option-2'


def test_transform_clock_passes_through_unknown_and_absent():
    # Unknown value is left untouched rather than dropped.
    assert r._transform_clock({'network_type': 'option-1'})['network_type'] == 'option-1'
    # Absent key stays absent; other fields are preserved.
    out = r._transform_clock({'mode': 'auto'})
    assert 'network_type' not in out
    assert out['mode'] == 'auto'


def test_transform_clock_does_not_mutate_input():
    src = {'network_type': '1'}
    r._transform_clock(src)
    assert src['network_type'] == '1'  # original dict untouched
