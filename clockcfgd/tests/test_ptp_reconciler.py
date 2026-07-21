"""Unit tests for clockcfgd.PtpReconciler.reconcile().

These exercise the reconciler state machine without a real CONFIG_DB / STATE_DB
or supervisord: the reconciler is built via __new__ (bypassing the DB-connecting
__init__) and its collaborators are injected / monkeypatched. swsscommon is only
needed to import the clockcfgd module, so the whole module is skipped where it is
unavailable (e.g. a bare dev box); it is present in the wheel build slave.
"""

import pytest

pytest.importorskip('swsscommon')

from clockcfgd import clockcfgd as cfg  # noqa: E402


# --- test doubles ---

class FakeConfigDB:
    def __init__(self, tables):
        self._tables = tables

    def get_table(self, name):
        return self._tables.get(name, {})


class FakeState:
    def __init__(self):
        self.validations = []

    def write_validation(self, config_valid, reason, instance_status):
        self.validations.append((config_valid, reason, instance_status))


class GoodTs(cfg.ptp_validator.PortTsInfoProvider):
    def supports_hw_timestamping(self, ifname):
        return True

    def get_phc_index(self, ifname):
        return 0


def make_reconciler(tables, last_clock_source='ptp', last_hash=None):
    recon = cfg.PtpReconciler.__new__(cfg.PtpReconciler)
    recon.config_db = FakeConfigDB(tables)
    recon.state = FakeState()
    recon.ts_provider = GoodTs()
    recon.last_clock_source = last_clock_source
    recon.last_rendered_hash = last_hash
    return recon


@pytest.fixture
def lifecycle(monkeypatch):
    """Record ptp4l lifecycle + UDS calls; stub the renderer and mark ptp4l
    reachable by default. Returns the call log."""
    calls = []
    monkeypatch.setattr(cfg, 'stop_ptp4l', lambda: calls.append('stop'))
    monkeypatch.setattr(cfg, 'start_ptp4l', lambda: calls.append('start'))
    monkeypatch.setattr(cfg, 'ptp4l_uds_reachable', lambda: True)
    monkeypatch.setattr(cfg, 'clocksyncd_set_1pps',
                        lambda state: calls.append(('set_1pps', state)))
    monkeypatch.setattr(cfg.ptp_renderer, 'render', lambda snapshot: 'RENDERED')
    monkeypatch.setattr(cfg.ptp_renderer, 'content_hash', lambda content: 'HASH')
    monkeypatch.setattr(cfg.ptp_renderer, 'write_atomic',
                        lambda content: calls.append('write'))
    monkeypatch.setattr(cfg, 'clocksyncd_notify_ptp4l',
                        lambda state: calls.append(('notify', state)))
    return calls


def _valid_bc(**clock):
    base = {'mode': 'boundary-clock', 'network_transport': 'l2'}
    base.update(clock)
    return {
        'PTP_CLOCK': {'GLOBAL': base},
        'PTP_PORT': {'Ethernet0': {'role': 'auto'}, 'Ethernet4': {'role': 'auto'}},
    }


# --- Step A: clock_source change coordination (defect 1) ---

def test_1pps_failure_does_not_advance_source_or_start_ptp4l(lifecycle, monkeypatch):
    """A 1pps request failure must leave last_clock_source stale (so the next
    reconcile retries) and must NOT start ptp4l with an unconfirmed pin direction."""
    def boom(state):
        raise OSError('clocksyncd unreachable')
    monkeypatch.setattr(cfg, 'clocksyncd_set_1pps', boom)

    tables = {
        'PTP_CLOCK': {'GLOBAL': {'mode': 'boundary-clock',
                                 'network_transport': 'l2',
                                 'clock_source': '1pps',
                                 'client_only': 'false'}},
        'PTP_PORT': {'Ethernet0': {'role': 'master'},
                     'Ethernet4': {'role': 'master'}},
    }
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()

    assert recon.last_clock_source == 'ptp'        # NOT advanced -> will retry
    assert 'start' not in lifecycle                # ptp4l never started
    assert 'stop' in lifecycle                     # old instance stopped first
    assert recon.state.validations[-1] == (
        'no', recon.state.validations[-1][1], 'not-running')
    assert '1pps' in recon.state.validations[-1][1]


def test_1pps_success_advances_and_starts(lifecycle):
    tables = {
        'PTP_CLOCK': {'GLOBAL': {'mode': 'boundary-clock',
                                 'network_transport': 'l2',
                                 'clock_source': '1pps',
                                 'client_only': 'false'}},
        'PTP_PORT': {'Ethernet0': {'role': 'master'},
                     'Ethernet4': {'role': 'master'}},
    }
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()

    assert ('set_1pps', 'disable') in lifecycle    # clock_source=1pps -> 1pps disable (pin input)
    assert recon.last_clock_source == '1pps'
    assert 'write' in lifecycle and 'start' in lifecycle
    assert recon.state.validations[-1] == ('yes', '', 'running')


def test_ptp_source_maps_to_1pps_enable(lifecycle):
    recon = make_reconciler(_valid_bc(clock_source='ptp'), last_clock_source='1pps')
    recon.reconcile()
    assert ('set_1pps', 'enable') in lifecycle     # clock_source=ptp -> 1pps enable (pin output)


# --- Step B: mode=disable ---

def test_disable_stops_ptp4l(lifecycle):
    # clockcfgd stops ptp4l but does NOT clear STATE_DB tables; clocksyncd
    # retires them on the UDS-down grace period (single-owner model, LLD §379).
    tables = {'PTP_CLOCK': {'GLOBAL': {'mode': 'disable'}}, 'PTP_PORT': {}}
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()

    assert 'stop' in lifecycle
    assert 'start' not in lifecycle
    assert recon.state.validations[-1] == ('n/a', '', 'not-running')


# --- Step C: invalid config suppresses startup (no STATE_DB clear) ---

def test_invalid_config_stops_ptp4l(lifecycle):
    tables = {
        'PTP_CLOCK': {'GLOBAL': {'mode': 'boundary-clock', 'network_transport': 'l2'}},
        'PTP_PORT': {'Ethernet0': {'role': 'auto'}},  # BC with 1 port -> invalid
    }
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()

    assert 'stop' in lifecycle
    assert 'start' not in lifecycle
    cv, reason, status = recon.state.validations[-1]
    assert cv == 'no' and status == 'not-running'
    assert 'PTP_ERR_BC_REQUIRES_TWO_PORTS' in reason


# --- Step D: render failure suppresses startup (no STATE_DB clear) ---

def test_render_failure_stops_ptp4l(lifecycle, monkeypatch):
    def boom(snapshot):
        raise RuntimeError('bad template')
    monkeypatch.setattr(cfg.ptp_renderer, 'render', boom)

    recon = make_reconciler(_valid_bc(), last_clock_source='ptp')
    recon.reconcile()

    assert 'stop' in lifecycle
    assert 'start' not in lifecycle
    cv, reason, status = recon.state.validations[-1]
    assert cv == 'no' and status == 'not-running'
    assert 'render' in reason


# --- Step D: no-op when rendered config is unchanged and ptp4l is up ---

def test_no_restart_when_hash_unchanged_and_reachable(lifecycle):
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash='HASH')
    recon.reconcile()

    assert 'write' not in lifecycle
    assert 'start' not in lifecycle
    assert recon.state.validations[-1] == ('yes', '', 'running')


def test_restart_when_ptp4l_crashed_even_if_hash_unchanged(lifecycle, monkeypatch):
    # Same rendered hash, but ptp4l UDS unreachable -> reconciler must restart.
    # Model readiness as "reachable once (re)started": the need_restart check
    # sees it down (forcing a restart); the post-start probe sees it up again.
    monkeypatch.setattr(cfg, 'ptp4l_uds_reachable', lambda: 'start' in lifecycle)
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash='HASH')
    recon.reconcile()

    assert 'start' in lifecycle
    assert recon.state.validations[-1] == ('yes', '', 'running')


# --- ptp4l lifecycle notifications to clocksyncd ---

def test_notify_started_on_cold_start(lifecycle):
    # last_rendered_hash is None -> the bring-up is a cold start.
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash=None)
    recon.reconcile()
    assert ('notify', 'started') in lifecycle
    assert ('notify', 'restarted') not in lifecycle


def test_notify_restarted_on_config_change(lifecycle):
    # ptp4l was already running a (different) rendered config -> in-place restart.
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash='OLDHASH')
    recon.reconcile()
    assert ('notify', 'restarted') in lifecycle
    assert ('notify', 'started') not in lifecycle


def test_notify_restarted_on_crash(lifecycle, monkeypatch):
    # Same rendered hash but ptp4l was down -> relaunch is reported as 'restarted'
    # (last_rendered_hash is set, so it is not a cold start).
    monkeypatch.setattr(cfg, 'ptp4l_uds_reachable', lambda: 'start' in lifecycle)
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash='HASH')
    recon.reconcile()
    assert ('notify', 'restarted') in lifecycle


def test_notify_stopped_on_disable(lifecycle):
    tables = {'PTP_CLOCK': {'GLOBAL': {'mode': 'disable'}}, 'PTP_PORT': {}}
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_notify_stopped_on_invalid_config(lifecycle):
    tables = {
        'PTP_CLOCK': {'GLOBAL': {'mode': 'boundary-clock', 'network_transport': 'l2'}},
        'PTP_PORT': {'Ethernet0': {'role': 'auto'}},  # BC with 1 port -> invalid
    }
    recon = make_reconciler(tables, last_clock_source='ptp')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_notify_stopped_on_render_failure(lifecycle, monkeypatch):
    def boom(snapshot):
        raise RuntimeError('bad template')
    monkeypatch.setattr(cfg.ptp_renderer, 'render', boom)
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp')
    recon.reconcile()
    assert ('notify', 'stopped') in lifecycle


def test_no_notify_when_nothing_changes(lifecycle):
    # Rendered hash unchanged and ptp4l reachable -> no lifecycle action, no notify.
    recon = make_reconciler(_valid_bc(), last_clock_source='ptp', last_hash='HASH')
    recon.reconcile()
    assert not any(isinstance(c, tuple) and c[0] == 'notify' for c in lifecycle)


# --- clocksyncd_notify_ptp4l helper contract ---

def test_notify_ptp4l_sends_expected_message(monkeypatch):
    sent = []
    monkeypatch.setattr(cfg, '_clocksyncd_call',
                        lambda domain, command, params, timeout:
                        sent.append((domain, command, params)))
    cfg.clocksyncd_notify_ptp4l('started')
    assert sent == [('ptp', 'ptp4l', {'state': 'started'})]


def test_notify_ptp4l_rejects_non_past_tense_state(monkeypatch):
    sent = []
    monkeypatch.setattr(cfg, '_clocksyncd_call',
                        lambda domain, command, params, timeout: sent.append(1))
    with pytest.raises(ValueError):
        cfg.clocksyncd_notify_ptp4l('start')   # imperative form not allowed
    assert sent == []                          # rejected before any send


def test_notify_ptp4l_swallows_transport_error(monkeypatch):
    def boom(domain, command, params, timeout):
        raise OSError('clocksyncd down')
    monkeypatch.setattr(cfg, '_clocksyncd_call', boom)
    cfg.clocksyncd_notify_ptp4l('restarted')   # best-effort: must NOT raise
