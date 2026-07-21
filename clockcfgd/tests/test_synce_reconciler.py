"""Unit tests for clockcfgd.SynceReconciler — focused on the pll_mode UDS
coordination with clocksyncd (the pll_mode path, parallel to the PTP
1pps path).

swsscommon is only needed to import the clockcfgd module; the whole module is
skipped where it is unavailable (present in the wheel build slave).
"""

import pytest

pytest.importorskip('swsscommon')

from clockcfgd import clockcfgd as cfg  # noqa: E402


class FakeConfigDB:
    def __init__(self, tables):
        self._tables = tables

    def get_table(self, name):
        return self._tables.get(name, {})


class FakeState:
    def __init__(self):
        self.validations = []
        self.cleared = 0

    def write_validation(self, config_valid, reason, instance_status):
        self.validations.append((config_valid, reason, instance_status))

    def clear_synce_instance_tables(self):
        self.cleared += 1


def make_reconciler(tables, last_pll_mode='auto', last_hash=None):
    recon = cfg.SynceReconciler.__new__(cfg.SynceReconciler)
    recon.config_db = FakeConfigDB(tables)
    recon.state = FakeState()
    recon.last_pll_mode = last_pll_mode
    recon.last_rendered_hash = last_hash
    return recon


@pytest.fixture
def lifecycle(monkeypatch):
    """Record esmcd lifecycle + pll_mode calls; stub the renderer."""
    calls = []
    monkeypatch.setattr(cfg, 'stop_esmcd', lambda: calls.append('stop'))
    monkeypatch.setattr(cfg, 'start_esmcd', lambda: calls.append('start'))
    monkeypatch.setattr(cfg, 'clocksyncd_set_pll_mode',
                        lambda mode: calls.append(('set_pll_mode', mode)))
    monkeypatch.setattr(cfg.synce_renderer, 'render', lambda snapshot: 'RENDERED')
    monkeypatch.setattr(cfg.synce_renderer, 'content_hash', lambda content: 'HASH')
    monkeypatch.setattr(cfg.synce_renderer, 'write_atomic',
                        lambda content: calls.append('write'))
    monkeypatch.setattr(cfg, 'clocksyncd_notify_esmcd',
                        lambda state: calls.append(('notify', state)))
    return calls


def _synce(mode='auto', pll_mode='auto', ports=None):
    clock = {'mode': mode, 'pll_mode': pll_mode}
    return {
        'SYNCE_CLOCK': {'GLOBAL': clock},
        'SYNCE_PORT': ports or {'Ethernet0': {}},
        'PORT': {'Ethernet0': {}},
    }


def test_pll_mode_change_sends_set_pll_mode(lifecycle):
    recon = make_reconciler(_synce(mode='auto', pll_mode='hold'), last_pll_mode='auto')
    recon.reconcile()
    assert ('set_pll_mode', 'hold') in lifecycle
    assert recon.last_pll_mode == 'hold'
    # config is otherwise valid -> esmcd rendered + started
    assert 'start' in lifecycle
    assert recon.state.validations[-1] == ('yes', '', 'running')


def test_pll_mode_unchanged_does_not_send(lifecycle):
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'), last_pll_mode='auto')
    recon.reconcile()
    assert not any(isinstance(c, tuple) and c[0] == 'set_pll_mode' for c in lifecycle)


def test_first_reconcile_fires_once_from_sentinel(lifecycle):
    # last_pll_mode == '' (sentinel) -> first reconcile issues one pll_mode request.
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'), last_pll_mode='')
    recon.reconcile()
    assert ('set_pll_mode', 'auto') in lifecycle
    assert recon.last_pll_mode == 'auto'


def test_set_pll_mode_failure_does_not_advance_or_start(lifecycle, monkeypatch):
    def boom(mode):
        raise OSError('clocksyncd unreachable')
    monkeypatch.setattr(cfg, 'clocksyncd_set_pll_mode', boom)

    recon = make_reconciler(_synce(mode='auto', pll_mode='free'), last_pll_mode='auto')
    recon.reconcile()

    assert recon.last_pll_mode == 'auto'           # NOT advanced -> will retry
    assert 'start' not in lifecycle                # esmcd not started
    cv, reason, status = recon.state.validations[-1]
    assert cv == 'no' and status == 'not-running'
    assert 'pll_mode' in reason


def test_pll_mode_change_still_coordinated_when_disabled(lifecycle):
    # Even with mode=disable the pll_mode change is pushed to clocksyncd first,
    # then the disable path clears instance tables.
    recon = make_reconciler(_synce(mode='disable', pll_mode='hold'), last_pll_mode='auto')
    recon.reconcile()
    assert ('set_pll_mode', 'hold') in lifecycle
    assert recon.last_pll_mode == 'hold'
    assert recon.state.cleared == 1
    assert recon.state.validations[-1] == ('n/a', '', 'not-running')


def test_set_pll_mode_validates_mode_argument():
    with pytest.raises(ValueError):
        cfg.clocksyncd_set_pll_mode('bogus')


# --- esmcd lifecycle notifications to clocksyncd ---

def test_notify_started_on_cold_start(lifecycle):
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'),
                            last_pll_mode='auto', last_hash=None)
    recon.reconcile()
    assert ('notify', 'started') in lifecycle
    assert ('notify', 'restarted') not in lifecycle


def test_notify_restarted_on_config_change(lifecycle):
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'),
                            last_pll_mode='auto', last_hash='OLDHASH')
    recon.reconcile()
    assert ('notify', 'restarted') in lifecycle
    assert ('notify', 'started') not in lifecycle


def test_notify_stopped_on_disable(lifecycle):
    recon = make_reconciler(_synce(mode='disable', pll_mode='auto'),
                            last_pll_mode='auto')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_notify_stopped_on_invalid_config(lifecycle, monkeypatch):
    monkeypatch.setattr(cfg.synce_validator, 'validate',
                        lambda snapshot: ['SYNCE_ERR_FAKE'])
    monkeypatch.setattr(cfg.synce_validator, 'format_reason',
                        lambda failures: 'fake invalid')
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'), last_pll_mode='auto')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_notify_stopped_on_render_failure(lifecycle, monkeypatch):
    def boom(snapshot):
        raise RuntimeError('bad template')
    monkeypatch.setattr(cfg.synce_renderer, 'render', boom)
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'), last_pll_mode='auto')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_no_notify_when_nothing_changes(lifecycle):
    recon = make_reconciler(_synce(mode='auto', pll_mode='auto'),
                            last_pll_mode='auto', last_hash='HASH')
    recon.reconcile()
    assert not any(isinstance(c, tuple) and c[0] == 'notify' for c in lifecycle)


# --- clocksyncd_notify_esmcd helper contract ---

def test_notify_esmcd_sends_expected_message(monkeypatch):
    sent = []
    monkeypatch.setattr(cfg, '_clocksyncd_call',
                        lambda domain, command, params, timeout:
                        sent.append((domain, command, params)))
    cfg.clocksyncd_notify_esmcd('started')
    assert sent == [('synce', 'esmcd', {'state': 'started'})]


def test_notify_esmcd_rejects_non_past_tense_state(monkeypatch):
    sent = []
    monkeypatch.setattr(cfg, '_clocksyncd_call',
                        lambda domain, command, params, timeout: sent.append(1))
    with pytest.raises(ValueError):
        cfg.clocksyncd_notify_esmcd('stop')   # imperative form not allowed
    assert sent == []


def test_notify_esmcd_swallows_transport_error(monkeypatch):
    def boom(domain, command, params, timeout):
        raise OSError('clocksyncd down')
    monkeypatch.setattr(cfg, '_clocksyncd_call', boom)
    cfg.clocksyncd_notify_esmcd('stopped')   # best-effort: must NOT raise
