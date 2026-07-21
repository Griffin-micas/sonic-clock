"""Unit tests for clockcfgd.ptp_renderer helpers.

Note: render() itself loads the ptp4l.conf.j2 template that docker-clock
installs at /usr/share/sonic/templates/, which is not present in the wheel
test environment, so it is not exercised here. The reconciler tests cover the
render() call path with a stubbed renderer. These tests cover the pure helpers
that the reconciler relies on: content_hash (no-op-restart detection) and
write_atomic (so ptp4l never sees a partial file).
"""

import os

from clockcfgd import ptp_renderer as r


def test_content_hash_is_stable_and_distinguishing():
    assert r.content_hash('abc') == r.content_hash('abc')
    assert r.content_hash('abc') != r.content_hash('abd')


def test_write_atomic_writes_full_content(tmp_path):
    target = str(tmp_path / 'ptp4l.conf')
    r.write_atomic('hello world\n', target)
    with open(target) as f:
        assert f.read() == 'hello world\n'


def test_write_atomic_overwrites_existing(tmp_path):
    target = tmp_path / 'ptp4l.conf'
    target.write_text('old contents')
    r.write_atomic('new contents', str(target))
    assert target.read_text() == 'new contents'


def test_write_atomic_leaves_no_temp_files(tmp_path):
    target = str(tmp_path / 'ptp4l.conf')
    r.write_atomic('data', target)
    leftovers = [n for n in os.listdir(str(tmp_path)) if n.startswith('.ptp4l.conf.')]
    assert leftovers == []


def test_write_atomic_cleans_up_temp_on_failure(tmp_path):
    # Passing a non-str makes f.write() raise mid-operation; write_atomic must
    # unlink its tempfile and re-raise rather than leaking a partial file.
    target = str(tmp_path / 'ptp4l.conf')
    try:
        r.write_atomic(12345, target)
        assert False, 'expected write_atomic to raise'
    except TypeError:
        pass
    assert not os.path.exists(target)
    leftovers = [n for n in os.listdir(str(tmp_path)) if n.startswith('.ptp4l.conf.')]
    assert leftovers == []
