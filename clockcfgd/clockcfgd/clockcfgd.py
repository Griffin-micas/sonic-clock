"""clockcfgd - SONiC clock configuration daemon.

Runs inside docker-clock. Owns two independent reconcilers driven by CONFIG_DB:

  * PtpReconciler  — subscribes (PTP_CLOCK, PTP_PORT), validates against the
    PTP Validation Rule Catalog, renders ptp4l.conf from a Jinja2 template,
    and reconciles ptp4l via supervisorctl. On a runtime clock_source change
    it issues a synchronous UDS request to clocksyncd (domain=ptp, command=1pps)
    to set the 1PPS pin direction before restarting ptp4l.
  * SynceReconciler — subscribes (SYNCE_CLOCK, SYNCE_PORT), validates against
    the SyncE rule set, renders synce.conf, and reconciles esmcd via
    supervisorctl. On a runtime pll_mode change it issues a synchronous UDS
    request to clocksyncd (domain=synce, command=pll_mode), parallel to the
    PTP 1pps path.

The two reconcilers share the main event loop, each with its own debounce
window. A failure in one domain does not affect the other.

The clocksyncd UDS wire protocol (newline-delimited JSON request/response) is
defined by doc/ptp/clocksyncd-ipc.md.

Design reference: doc/ptp/PTP_LLD.md and doc/ptp/esmc-config-format.md.
Entry point: `python3 -m clockcfgd` (see __main__.py).
"""

import ctypes
import fcntl
import json
import logging
import logging.handlers
import os
import signal
import socket
import struct
import subprocess
import sys
import time

from swsscommon import swsscommon

from . import ptp_renderer, ptp_validator, synce_renderer, synce_validator

# === Tunables ===

# CONFIG_DB event debounce: CLI commands often produce multiple HSETs;
# coalescing avoids restarting daemons for every intermediate write.
COALESCE_WINDOW_SEC = 0.2

# Idle select() tick so SIGTERM is observed within ~1s.
IDLE_TICK_MS = 1000

# clocksyncd UDS server path and wire limits (doc/ptp/clocksyncd-ipc.md).
CLOCKSYNCD_UDS_PATH = '/var/run/sonic/clocksyncd.sock'

# Per-message byte cap from the IPC spec; both peers must reject anything larger.
CLOCKSYNCD_MAX_MSG_BYTES = 1024

# UDS call timeout. Per LLD §820 step 4 a 1pps direction change blocks the event
# loop until the hardware transition completes; 3s is generous.
CLOCKSYNCD_UDS_TIMEOUT = 3.0

# ptp4l UDS socket (default location). Used only for reachability probing.
PTP4L_UDS_PATH = '/var/run/ptp4l'

# Bound on how long we wait for ptp4l to become reachable after start.
PTP4L_START_PROBE_SEC = 2.0
PTP4L_START_PROBE_INTERVAL = 0.1


# === ETHTOOL_GET_TS_INFO via ioctl (port runtime check) ===

SIOCETHTOOL = 0x8946
ETHTOOL_GET_TS_INFO = 0x41

# bits from include/uapi/linux/net_tstamp.h
SOF_TIMESTAMPING_TX_HARDWARE = 1 << 0
SOF_TIMESTAMPING_RX_HARDWARE = 1 << 2
SOF_TIMESTAMPING_RAW_HARDWARE = 1 << 6
_HW_TS_REQUIRED = (SOF_TIMESTAMPING_TX_HARDWARE |
                   SOF_TIMESTAMPING_RX_HARDWARE |
                   SOF_TIMESTAMPING_RAW_HARDWARE)


class _EthtoolTsInfo(ctypes.Structure):
    _fields_ = [
        ('cmd', ctypes.c_uint32),
        ('so_timestamping', ctypes.c_uint32),
        ('phc_index', ctypes.c_int32),
        ('tx_types', ctypes.c_uint32),
        ('tx_reserved', ctypes.c_uint32 * 3),
        ('rx_filters', ctypes.c_uint32),
        ('rx_reserved', ctypes.c_uint32 * 3),
    ]


class EthtoolTsInfoProvider(ptp_validator.PortTsInfoProvider):
    """Real PortTsInfoProvider backed by SIOCETHTOOL/ETHTOOL_GET_TS_INFO."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def _query(self, ifname):
        info = _EthtoolTsInfo(cmd=ETHTOOL_GET_TS_INFO)
        ifr = struct.pack('16sP',
                          ifname.encode('utf-8')[:15],
                          ctypes.addressof(info))
        # ioctl expects a mutable buffer; ifr is bytes but the kernel only
        # writes through the pointer it dereferences from ifr_data.
        fcntl.ioctl(self._sock.fileno(), SIOCETHTOOL, ifr)
        return info

    def supports_hw_timestamping(self, ifname):
        try:
            info = self._query(ifname)
        except OSError as e:
            logger.warning('ETHTOOL_GET_TS_INFO on %s failed: %s', ifname, e)
            return False
        return (info.so_timestamping & _HW_TS_REQUIRED) == _HW_TS_REQUIRED

    def get_phc_index(self, ifname):
        try:
            info = self._query(ifname)
        except OSError:
            return None
        return info.phc_index


# === supervisorctl wrappers ===

def _supervisorctl(action, program):
    try:
        subprocess.run(
            ['supervisorctl', action, program],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        logger.warning('supervisorctl %s %s timed out', action, program)


def start_ptp4l():
    _supervisorctl('start', 'ptp4l')


def stop_ptp4l():
    _supervisorctl('stop', 'ptp4l')


def start_esmcd():
    _supervisorctl('start', 'esmcd')


def stop_esmcd():
    _supervisorctl('stop', 'esmcd')


def ptp4l_uds_reachable():
    """ptp4l opens its UDS only after it has parsed config and bound sockets,
    so socket presence is a usable readiness signal."""
    return os.path.exists(PTP4L_UDS_PATH)


# === UDS client to clocksyncd ===
#
# Wire protocol: newline-delimited UTF-8 JSON, one request and one response per
# short-lived connection, synchronous. See doc/ptp/clocksyncd-ipc.md.

# Accepted SyncE PLL modes (CONFIG_DB.SYNCE_CLOCK|GLOBAL.pll_mode).
PLL_MODES = ('auto', 'hold', 'free')

# request_id must be a positive integer: the spec reserves 0 for responses whose
# request_id could not be parsed, so a client must never send 0.
_last_request_id = 0


def _next_request_id():
    """Monotonic request_id in [1, 2**31-1], wrapping without ever yielding 0.
    clockcfgd is single-threaded (one event loop drives both reconcilers), so a
    plain counter needs no lock."""
    global _last_request_id
    _last_request_id += 1
    if _last_request_id > 0x7fffffff:
        _last_request_id = 1
    return _last_request_id


def _clocksyncd_call(domain, command, params, timeout):
    """Issue one JSON request to clocksyncd and return the parsed response dict.

    Per doc/ptp/clocksyncd-ipc.md: one newline-delimited JSON object each way on
    a dedicated short-lived connection, each <= CLOCKSYNCD_MAX_MSG_BYTES bytes.
    Success is error_code == 0; any non-zero error_code raises.

    Raises RuntimeError on protocol failure (oversized / malformed / non-zero
    error_code / request_id mismatch).
    Raises OSError / socket.timeout on transport failure.
    """
    request_id = _next_request_id()
    payload = json.dumps(
        {'type': 'request', 'request_id': request_id, 'domain': domain,
         'command': command, 'params': params},
        separators=(',', ':'),
    ) + '\n'
    encoded = payload.encode('utf-8')
    if len(encoded) > CLOCKSYNCD_MAX_MSG_BYTES:
        raise RuntimeError('clocksyncd request exceeds %d bytes' % CLOCKSYNCD_MAX_MSG_BYTES)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(CLOCKSYNCD_UDS_PATH)
        sock.sendall(encoded)
        buf = b''
        while b'\n' not in buf:
            chunk = sock.recv(256)
            if not chunk:
                raise RuntimeError('clocksyncd closed UDS without responding')
            buf += chunk
            if len(buf) > CLOCKSYNCD_MAX_MSG_BYTES:
                raise RuntimeError('clocksyncd response exceeds %d bytes' % CLOCKSYNCD_MAX_MSG_BYTES)

    raw = buf.split(b'\n', 1)[0]
    try:
        resp = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as e:
        raise RuntimeError('clocksyncd response is not valid JSON: %s' % e)
    if not isinstance(resp, dict):
        raise RuntimeError('clocksyncd response is not a JSON object')

    error_code = resp.get('error_code')
    if error_code != 0:
        # Failure responses may carry request_id=0 / domain="unknown" (e.g. a
        # MALFORMED reply produced before the id was parsed), so surface the
        # server's message instead of enforcing the id echo here.
        raise RuntimeError('clocksyncd error_code={0!r}: {1}'.format(
            error_code, resp.get('message', '')))
    if resp.get('request_id') != request_id:
        raise RuntimeError(
            'clocksyncd success response request_id mismatch: sent {0}, got {1!r}'.format(
                request_id, resp.get('request_id')))
    return resp


def clocksyncd_set_1pps(state, timeout=CLOCKSYNCD_UDS_TIMEOUT):
    """Set the PTP 1PPS pin via clocksyncd (domain=ptp, command=1pps).

    state is 'enable' or 'disable'. Per doc/ptp/clocksyncd-ipc.md: enable = pin
    output direction (clock_source=ptp); disable = pin input direction
    (clock_source=1pps, the device samples an external 1PPS reference)."""
    if state not in ('enable', 'disable'):
        raise ValueError("1pps state must be 'enable' or 'disable', got %r" % state)
    _clocksyncd_call('ptp', '1pps', {'state': state}, timeout)


def _clocksyncd_notify_lifecycle(domain, command, state, timeout):
    """Best-effort notify clocksyncd of a lifecycle transition of a config-driven
    process clockcfgd manages (command='ptp4l' under domain='ptp', or
    command='esmcd' under domain='synce'). state is past tense -- it reports an
    event that already happened, not a command:
      'started'   - (re)started from a stopped state (cold start)
      'restarted' - bounced in place to reload config (was already running)
      'stopped'   - stopped and left down

    clockcfgd only reports its lifecycle intent; it does NOT probe whether the
    process actually came up before sending 'started' / 'restarted' -- clocksyncd
    is expected to act and retry on its own until the process answers. Both
    ptp4l and esmcd are autostart=false / autorestart=false (clockcfgd is their
    sole lifecycle driver via supervisorctl), so every transition flows through
    clockcfgd and there is no behind-the-back respawn to miss.

    Fire-and-forget: a delivery failure (clocksyncd down, protocol error) must
    never disrupt lifecycle management, so all errors are logged and swallowed
    rather than propagated to the caller."""
    if state not in ('started', 'restarted', 'stopped'):
        raise ValueError(
            "lifecycle state must be 'started', 'restarted' or 'stopped', got %r" % state)
    try:
        _clocksyncd_call(domain, command, {'state': state}, timeout)
    except (OSError, RuntimeError) as e:
        logger.warning('failed to notify clocksyncd of %s %s: %s', command, state, e)


def clocksyncd_notify_ptp4l(state, timeout=CLOCKSYNCD_UDS_TIMEOUT):
    """ptp4l lifecycle notification (domain=ptp, command=ptp4l).
    See _clocksyncd_notify_lifecycle."""
    _clocksyncd_notify_lifecycle('ptp', 'ptp4l', state, timeout)


def clocksyncd_notify_esmcd(state, timeout=CLOCKSYNCD_UDS_TIMEOUT):
    """esmcd (SyncE ESMC) lifecycle notification (domain=synce, command=esmcd).
    See _clocksyncd_notify_lifecycle."""
    _clocksyncd_notify_lifecycle('synce', 'esmcd', state, timeout)


def clocksyncd_set_pll_mode(pll_mode, timeout=CLOCKSYNCD_UDS_TIMEOUT):
    """Set the SyncE DPLL PLL mode via clocksyncd (domain=synce, command=pll_mode).

    SyncE counterpart of clocksyncd_set_1pps; same JSON transport and failure
    contract. clocksyncd drives the mode down to the hardware DPLL."""
    if pll_mode not in PLL_MODES:
        raise ValueError('pll_mode must be one of %r, got %r' % (PLL_MODES, pll_mode))
    _clocksyncd_call('synce', 'pll_mode', {'mode': pll_mode}, timeout)


# === STATE_DB writers ===

class PtpStatePublisher:
    """Owns writes to PTP_VALIDATION_TABLE only. PTP_CLOCK_TABLE,
    PTP_PORT_TABLE, and PTP_1PPS_TABLE are owned exclusively by clocksyncd
    (single-owner model, LLD §379): clockcfgd never writes or clears them.
    When no valid instance should run, clockcfgd simply stops ptp4l; clocksyncd
    retires the stale tables once the ptp4l UDS stays unreachable past its
    grace period."""

    def __init__(self, state_db):
        self._validation = swsscommon.Table(state_db, 'PTP_VALIDATION_TABLE')

    def write_validation(self, config_valid, reason, instance_status):
        self._validation.set('GLOBAL', [
            ('config_valid', config_valid),
            ('config_invalid_reason', reason),
            ('instance_status', instance_status),
        ])


class SynceStatePublisher:
    """SyncE counterpart of PtpStatePublisher. Owns SYNCE_VALIDATION_TABLE
    and instance-level cleanup of SYNCE_CLOCK_TABLE / SYNCE_PORT_TABLE."""

    def __init__(self, state_db):
        self._validation = swsscommon.Table(state_db, 'SYNCE_VALIDATION_TABLE')
        self._clock = swsscommon.Table(state_db, 'SYNCE_CLOCK_TABLE')
        self._port = swsscommon.Table(state_db, 'SYNCE_PORT_TABLE')

    def write_validation(self, config_valid, reason, instance_status):
        self._validation.set('GLOBAL', [
            ('config_valid', config_valid),
            ('config_invalid_reason', reason),
            ('instance_status', instance_status),
        ])

    def clear_synce_instance_tables(self):
        self._clock.delete('GLOBAL')
        for k in list(self._port.getKeys()):
            self._port.delete(k)


# === Config snapshot loaders ===

_PTP_SNAPSHOT_TABLES = ('PTP_CLOCK', 'PTP_PORT', 'VLAN_MEMBER',
                        'PORTCHANNEL_MEMBER', 'INTERFACE')

_SYNCE_SNAPSHOT_TABLES = ('SYNCE_CLOCK', 'SYNCE_PORT', 'PORT')


def load_ptp_snapshot(config_db):
    """Read all tables relevant to PTP validation/rendering in one pass."""
    return {tbl: config_db.get_table(tbl) for tbl in _PTP_SNAPSHOT_TABLES}


def load_synce_snapshot(config_db):
    """Read all tables relevant to SyncE validation/rendering in one pass."""
    return {tbl: config_db.get_table(tbl) for tbl in _SYNCE_SNAPSHOT_TABLES}


# === PTP reconciler ===

class PtpReconciler:
    """Computes desired state from CONFIG_DB and drives ptp4l +
    PTP_VALIDATION_TABLE to match. Idempotent: every reconcile() is a
    full pass with no diff-based shortcuts beyond a render-hash check
    that suppresses no-op restarts."""

    def __init__(self):
        self.config_db = swsscommon.ConfigDBConnector()
        self.config_db.connect()
        self._state_db = swsscommon.DBConnector('STATE_DB', 0)
        self.state = PtpStatePublisher(self._state_db)
        self.ts_provider = EthtoolTsInfoProvider()
        # Tracks last-seen clock_source so the 1pps request fires only on real
        # changes. '' is a sentinel that won't equal 'ptp' or '1pps', so the very
        # first reconcile issues one idempotent 1pps request — clocksyncd's
        # startup has already aligned the pin, so it's a no-op at the hardware
        # level (the spec defines repeated same-state requests as OK).
        self.last_clock_source = ''
        self.last_rendered_hash = None

    def reconcile(self):
        snapshot = load_ptp_snapshot(self.config_db)
        clock = snapshot.get('PTP_CLOCK', {}).get('GLOBAL', {})
        mode = clock.get('mode', 'disable')
        clock_source = clock.get('clock_source', 'ptp')

        # Step A: when clock_source has changed since the last reconcile,
        # coordinate with clocksyncd via UDS before doing anything else
        # (LLD §820 / §842). At startup last_clock_source == '' so this
        # fires once as a hardware-level no-op (clocksyncd already aligned).
        if clock_source != self.last_clock_source:
            ok = self._handle_clock_source_change(mode, clock_source)
            if not ok:
                # 1pps request failed; leave last_clock_source stale (do NOT
                # advance it) so the next reconcile re-detects the change and
                # retries the 1pps request before ptp4l is ever (re)started.
                # Advancing it here
                # would skip Step A next pass and start ptp4l against a pin whose
                # direction was never confirmed — exactly the PHC double-writer
                # hazard the UDS handshake exists to prevent (LLD §776/§820).
                return

        self.last_clock_source = clock_source

        # Step B: mode=disable -> ptp4l stopped. clocksyncd clears the
        # instance tables once ptp4l's UDS goes unreachable past the grace
        # period (single-owner model, LLD §379); clockcfgd does not touch them.
        if mode == 'disable':
            logger.info('PTP mode=disable: stopping ptp4l')
            stop_ptp4l()
            clocksyncd_notify_ptp4l('stopped')
            self.state.write_validation('n/a', '', 'not-running')
            self.last_rendered_hash = None
            return

        # Step C: validate (static rules always; runtime rules only when we
        # actually intend to start ptp4l).
        failures = ptp_validator.validate(snapshot, self.ts_provider)
        if failures:
            reason = ptp_validator.format_reason(failures)
            logger.warning('PTP configuration invalid: %s', reason)
            stop_ptp4l()
            clocksyncd_notify_ptp4l('stopped')
            self.state.write_validation('no', reason, 'not-running')
            self.last_rendered_hash = None
            return

        # Step D: render and reconcile ptp4l lifecycle.
        try:
            content = ptp_renderer.render(snapshot)
        except Exception as e:
            logger.exception('ptp4l.conf render failed')
            # A render failure means no valid instance can run, so stop ptp4l;
            # clocksyncd clears the instance tables on the resulting UDS-down
            # grace period, same as the invalid-config path (LLD §379).
            stop_ptp4l()
            clocksyncd_notify_ptp4l('stopped')
            self.state.write_validation('no',
                                        'template render error: {0}'.format(e),
                                        'not-running')
            self.last_rendered_hash = None
            return

        new_hash = ptp_renderer.content_hash(content)
        need_restart = (new_hash != self.last_rendered_hash) or (not ptp4l_uds_reachable())

        if not need_restart:
            self.state.write_validation('yes', '', 'running')
            return

        ptp_renderer.write_atomic(content)
        # Always stop then start for a deterministic restart; supervisorctl
        # treats start on a running program as a no-op, so explicit stop is
        # required to reload config. last_rendered_hash is None only when ptp4l
        # was not already running a rendered config, which distinguishes a cold
        # 'start' from an in-place 'restart' for the clocksyncd notification.
        starting_cold = self.last_rendered_hash is None
        stop_ptp4l()
        start_ptp4l()
        # Fire-and-forget: report intent without probing readiness (clocksyncd
        # retries the GM push until ptp4l answers). The clock_source-switch stop
        # at _handle_clock_source_change stays silent on purpose -- it is the
        # stop-half of the restart this block completes.
        clocksyncd_notify_ptp4l('started' if starting_cold else 'restarted')
        self.last_rendered_hash = new_hash

        # Brief probe so we can publish an accurate instance_status.
        deadline = time.monotonic() + PTP4L_START_PROBE_SEC
        while time.monotonic() < deadline:
            if ptp4l_uds_reachable():
                self.state.write_validation('yes', '', 'running')
                return
            time.sleep(PTP4L_START_PROBE_INTERVAL)
        # Config is valid but ptp4l didn't come up in time; let supervisord
        # surface the failure. Next reconcile will retry.
        logger.warning('ptp4l UDS did not become reachable within %.1fs',
                       PTP4L_START_PROBE_SEC)
        self.state.write_validation('yes', '', 'not-running')

    def _handle_clock_source_change(self, mode, new_clock_source):
        """Per LLD §820: stop ptp4l (if running), set the 1PPS pin direction via
        clocksyncd, then let the caller continue with render+start. Returns True
        on success. 1PPS state maps from clock_source: ptp -> enable (pin output),
        1pps -> disable (pin input)."""
        state = 'enable' if new_clock_source == 'ptp' else 'disable'
        logger.info('clock_source change -> %s; coordinating 1pps %s with clocksyncd',
                    new_clock_source, state)
        if mode != 'disable':
            stop_ptp4l()
            self.state.write_validation('n/a', '', 'not-running')
        try:
            clocksyncd_set_1pps(state)
        except Exception as e:
            logger.error('clocksyncd 1pps %s failed: %s', state, e)
            self.state.write_validation(
                'no',
                'clocksyncd 1pps {state} failed: {err}'.format(state=state, err=e),
                'not-running')
            return False
        logger.info('clocksyncd ACKed 1pps %s', state)
        return True


# === SyncE reconciler ===

class SynceReconciler:
    """SyncE counterpart of PtpReconciler. Drives esmcd + SYNCE_VALIDATION_TABLE
    to match CONFIG_DB. Same lifecycle shape (stop / validate / render / start).
    On a runtime pll_mode change it issues a synchronous UDS pll_mode request
    to clocksyncd — parallel to the PTP 1pps path — which drives the DPLL PLL
    mode down to hardware. SyncE source selection still feeds into clocksyncd
    indirectly via SYNCE_TABLE in STATE_DB, owned by esmcd.

    esmcd has no documented readiness UDS yet, so unlike the PTP path there
    is no post-start probe; instance_status is published optimistically after
    start_esmcd() returns. If esmcd fails to start, supervisord surfaces it
    and the next reconcile will retry."""

    def __init__(self):
        self.config_db = swsscommon.ConfigDBConnector()
        self.config_db.connect()
        self._state_db = swsscommon.DBConnector('STATE_DB', 0)
        self.state = SynceStatePublisher(self._state_db)
        # Tracks last-seen pll_mode so the pll_mode request fires only on real
        # changes. '' is a sentinel that won't equal any valid mode, so the first
        # reconcile issues one idempotent pll_mode request.
        self.last_pll_mode = ''
        self.last_rendered_hash = None

    def reconcile(self):
        snapshot = load_synce_snapshot(self.config_db)
        clock = snapshot.get('SYNCE_CLOCK', {}).get('GLOBAL', {})
        # SYNCE_CLOCK|GLOBAL absent is treated as mode=disable: nothing to run.
        mode = clock.get('mode', 'disable')
        pll_mode = clock.get('pll_mode', 'auto')

        # Step A: when pll_mode has changed, coordinate with clocksyncd via UDS
        # before anything else, parallel to the PTP 1pps path. At startup
        # last_pll_mode == '' so this fires once. clocksyncd drives the DPLL PLL
        # mode down to hardware (handler still being implemented colleague-side).
        if pll_mode != self.last_pll_mode:
            ok = self._handle_pll_mode_change(mode, pll_mode)
            if not ok:
                # pll_mode request failed; leave last_pll_mode stale (do NOT
                # advance it) so the next reconcile re-detects the change and
                # retries.
                return
        self.last_pll_mode = pll_mode

        # Step B: mode=disable -> esmcd stopped, instance tables cleared.
        if mode == 'disable':
            logger.info('SyncE mode=disable: stopping esmcd and clearing SyncE instance tables')
            stop_esmcd()
            clocksyncd_notify_esmcd('stopped')
            self.state.clear_synce_instance_tables()
            self.state.write_validation('n/a', '', 'not-running')
            self.last_rendered_hash = None
            return

        # Step C: validate.
        failures = synce_validator.validate(snapshot)
        if failures:
            reason = synce_validator.format_reason(failures)
            logger.warning('SyncE configuration invalid: %s', reason)
            stop_esmcd()
            clocksyncd_notify_esmcd('stopped')
            self.state.clear_synce_instance_tables()
            self.state.write_validation('no', reason, 'not-running')
            self.last_rendered_hash = None
            return

        # Step D: render and reconcile esmcd lifecycle.
        try:
            content = synce_renderer.render(snapshot)
        except Exception as e:
            logger.exception('synce.conf render failed')
            stop_esmcd()
            clocksyncd_notify_esmcd('stopped')
            self.state.write_validation('no',
                                        'template render error: {0}'.format(e),
                                        'not-running')
            self.last_rendered_hash = None
            return

        new_hash = synce_renderer.content_hash(content)
        if new_hash == self.last_rendered_hash:
            self.state.write_validation('yes', '', 'running')
            return

        synce_renderer.write_atomic(content)
        # last_rendered_hash is None only when esmcd was not already running a
        # rendered config, which distinguishes a cold 'started' from an in-place
        # 'restarted' for the clocksyncd notification.
        starting_cold = self.last_rendered_hash is None
        stop_esmcd()
        start_esmcd()
        # Fire-and-forget: report intent without probing readiness (esmcd has no
        # readiness UDS; clocksyncd retries on its own).
        clocksyncd_notify_esmcd('started' if starting_cold else 'restarted')
        self.last_rendered_hash = new_hash
        self.state.write_validation('yes', '', 'running')

    def _handle_pll_mode_change(self, mode, new_pll_mode):
        """Delegate a SyncE PLL mode change to clocksyncd via UDS, parallel to
        the PTP _handle_clock_source_change / 1pps path. Returns True on success.
        clocksyncd ACKs today and will drive the DPLL down to hardware once that
        handler is implemented colleague-side."""
        logger.info('SyncE pll_mode change -> %s; coordinating pll_mode with clocksyncd',
                    new_pll_mode)
        try:
            clocksyncd_set_pll_mode(new_pll_mode)
        except Exception as e:
            logger.error('clocksyncd pll_mode %s failed: %s', new_pll_mode, e)
            self.state.write_validation(
                'no',
                'clocksyncd pll_mode {mode} failed: {err}'.format(mode=new_pll_mode, err=e),
                'not-running')
            return False
        logger.info('clocksyncd ACKed pll_mode %s', new_pll_mode)
        return True


# === Main event loop ===

logger = logging.getLogger('clockcfgd')


def _setup_logging():
    logging.getLogger().setLevel(logging.INFO)
    # Container's rsyslogd is configured by docker-clock to forward stdout
    # syslog tags to /var/log/clock.log on the host (per LLD §107).
    # SysLogHandler() connects to /dev/log at construction time and raises if
    # the socket is absent (e.g. unit test environments); fall back to stdout
    # only in that case rather than letting the daemon fail to start.
    try:
        handler = logging.handlers.SysLogHandler(address='/dev/log')
        handler.setFormatter(logging.Formatter('clockcfgd[%(process)d]: %(message)s'))
        logging.getLogger().addHandler(handler)
    except (OSError, socket.error) as e:
        sys.stderr.write('clockcfgd: /dev/log unavailable, syslog disabled: {0}\n'.format(e))
    # Also surface to stdout so supervisord's stdout_syslog path catches it.
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter('%(asctime)s clockcfgd[%(process)d]: %(message)s'))
    logging.getLogger().addHandler(sh)


def _drain(subs):
    """Drain queued events from every sub in `subs`. Returns True iff at least
    one real key was popped (sub.pop() returns ('','',[]) when the queue is
    empty), meaning the caller's domain had work to debounce."""
    any_event = False
    for sub in subs:
        while True:
            key, _op, _fvs = sub.pop()
            if not key:
                break
            any_event = True
    return any_event


def main():
    _setup_logging()
    logger.info('clockcfgd starting')

    # Subscribe BEFORE the initial reconcile so events occurring during init
    # are queued and replayed by the main loop. PTP and SyncE share one
    # Select but live in independent sub lists / debounce state so failures
    # in one domain cannot affect the other.
    config_db_conn = swsscommon.DBConnector('CONFIG_DB', 0)
    sel = swsscommon.Select()
    ptp_subs = []
    synce_subs = []
    for table in ('PTP_CLOCK', 'PTP_PORT'):
        sub = swsscommon.SubscriberStateTable(config_db_conn, table)
        sel.addSelectable(sub)
        ptp_subs.append(sub)
    for table in ('SYNCE_CLOCK', 'SYNCE_PORT'):
        sub = swsscommon.SubscriberStateTable(config_db_conn, table)
        sel.addSelectable(sub)
        synce_subs.append(sub)

    ptp_reconciler = PtpReconciler()
    synce_reconciler = SynceReconciler()

    stop_requested = {'value': False}

    def _on_term(signum, _frame):
        logger.info('signal %d received; exiting', signum)
        stop_requested['value'] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    # Treat startup as a synthetic config event for each domain.
    for name, recon in (('PTP', ptp_reconciler), ('SyncE', synce_reconciler)):
        try:
            recon.reconcile()
        except Exception:
            logger.exception('initial %s reconcile failed; will retry on next event', name)

    # Per-domain debounce state: dict so the closure can mutate it in-place.
    domains = [
        {'name': 'PTP',   'subs': ptp_subs,   'recon': ptp_reconciler,   'pending': False, 'deadline': None},
        {'name': 'SyncE', 'subs': synce_subs, 'recon': synce_reconciler, 'pending': False, 'deadline': None},
    ]

    while not stop_requested['value']:
        # Wake at the earliest pending deadline, else idle tick.
        active_deadlines = [d['deadline'] for d in domains if d['deadline'] is not None]
        if active_deadlines:
            remaining = min(active_deadlines) - time.monotonic()
            timeout_ms = max(0, int(remaining * 1000))
        else:
            timeout_ms = IDLE_TICK_MS

        state, _ = sel.select(timeout_ms)

        if state == swsscommon.Select.OBJECT:
            # Drain each domain independently; a burst on PTP must not arm
            # SyncE's debounce and vice versa.
            for d in domains:
                if _drain(d['subs']):
                    d['pending'] = True
                    d['deadline'] = time.monotonic() + COALESCE_WINDOW_SEC
            continue

        # TIMEOUT (idle tick or debounce expiry). Run reconcile for any
        # domain whose debounce deadline has actually expired.
        now = time.monotonic()
        for d in domains:
            if d['pending'] and d['deadline'] is not None and now >= d['deadline']:
                d['pending'] = False
                d['deadline'] = None
                try:
                    d['recon'].reconcile()
                except Exception:
                    logger.exception('%s reconcile failed; will retry on next event', d['name'])

    # On exit we deliberately do NOT clear STATE_DB. PTP_VALIDATION_TABLE
    # cleanup, along with PTP_CLOCK_TABLE / PTP_PORT_TABLE / PTP_1PPS_TABLE,
    # is owned by clocksyncd's SIGTERM handler at container shutdown time
    # (LLD §378). The SyncE equivalents (SYNCE_VALIDATION_TABLE /
    # SYNCE_CLOCK_TABLE / SYNCE_PORT_TABLE) follow the same convention and
    # are left for the SyncE container-shutdown path to drop.
    logger.info('clockcfgd exited')
    return 0
