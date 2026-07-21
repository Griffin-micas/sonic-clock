"""PTP configuration Validation Rule Catalog (clockcfgd side).

Implements the 9 non-YANG-enforced rules from PTP_LLD.md §477 that
the clockcfgd column is marked for. Per LLD §447 this is intentionally
an independent implementation from the sonic-utilities CLI preflight:
the contract is the stable rule IDs and the triggering predicates,
not shared code.

Rules 1-6 (static): evaluated from the CONFIG_DB snapshot only.
Rules 7-9 (runtime): evaluated against a PortTsInfoProvider that
queries ETHTOOL_GET_TS_INFO / phc_index from inside the container.

Snapshot format (matches swsscommon.ConfigDBConnector.get_table output):
    {
        'PTP_CLOCK':           {'GLOBAL': {<field>: <value>, ...}},
        'PTP_PORT':            {<ifname>: {<field>: <value>, ...}, ...},
        'VLAN_MEMBER':         {(vlan, ifname): {...}, ...},
        'PORTCHANNEL_MEMBER':  {(po, ifname): {...}, ...},
        'INTERFACE':           {<ifname>: {...},
                                (<ifname>, '<addr>/<plen>'): {...}, ...},
    }
"""

# Rule IDs - contractual; must match LLD §477 and the CLI implementation.
PTP_ERR_OC_REQUIRES_ONE_PORT = 'PTP_ERR_OC_REQUIRES_ONE_PORT'
PTP_ERR_BC_REQUIRES_TWO_PORTS = 'PTP_ERR_BC_REQUIRES_TWO_PORTS'
PTP_ERR_PORT_IN_VLAN_MEMBER = 'PTP_ERR_PORT_IN_VLAN_MEMBER'
PTP_ERR_PORT_IN_PORTCHANNEL_MEMBER = 'PTP_ERR_PORT_IN_PORTCHANNEL_MEMBER'
PTP_ERR_L2_PORT_HAS_IP = 'PTP_ERR_L2_PORT_HAS_IP'
PTP_ERR_UDPV4_PORT_NO_IPV4 = 'PTP_ERR_UDPV4_PORT_NO_IPV4'
PTP_ERR_UDPV6_PORT_NO_IPV6 = 'PTP_ERR_UDPV6_PORT_NO_IPV6'
PTP_ERR_PORT_NO_HW_TIMESTAMPING = 'PTP_ERR_PORT_NO_HW_TIMESTAMPING'
PTP_ERR_PORT_NO_PHC_INDEX = 'PTP_ERR_PORT_NO_PHC_INDEX'
PTP_ERR_MULTIPLE_PHC = 'PTP_ERR_MULTIPLE_PHC'

# Unicast (cast_mode=unicast) rules. The first four are config-state
# self-consistency checks; PTP_ERR_UNICAST_NO_MASTER is instance-completeness
# (like the OC/BC cardinality rules). All are re-checked here as defense-in-depth
# before rendering; validate() already returns early for mode=disable, so they
# only fire when an instance is about to start.
PTP_ERR_UNICAST_REQUIRES_UDP = 'PTP_ERR_UNICAST_REQUIRES_UDP'
PTP_ERR_UNICAST_NO_MASTER = 'PTP_ERR_UNICAST_NO_MASTER'
PTP_ERR_MASTER_TABLE_REQUIRES_UNICAST = 'PTP_ERR_MASTER_TABLE_REQUIRES_UNICAST'
PTP_ERR_MASTER_PORT_HAS_UNICAST_MASTER = 'PTP_ERR_MASTER_PORT_HAS_UNICAST_MASTER'
PTP_ERR_MASTER_IP_FAMILY_MISMATCH = 'PTP_ERR_MASTER_IP_FAMILY_MISMATCH'

# clock_source=1pps grandmaster invariants. These are also enforced as YANG
# `must` rules (see sonic-ptp.yang) and rejected by the CLI, but clockcfgd
# re-checks them as defense-in-depth before rendering ptp4l.conf, so a direct
# CONFIG_DB write that bypasses the CLI/YANG cannot bring up ptp4l with a
# non-grandmaster topology (LLD §924 rendering policy and §948 operational
# notes). The IDs are local to clockcfgd: the CLI surfaces these as plain
# YANG-must messages without a rule-ID suffix.
PTP_ERR_1PPS_CLIENT_ONLY = 'PTP_ERR_1PPS_CLIENT_ONLY'
PTP_ERR_1PPS_REQUIRES_MASTER_ROLE = 'PTP_ERR_1PPS_REQUIRES_MASTER_ROLE'


class PortTsInfoProvider:
    """Interface for querying per-port hardware timestamping capability.

    Real implementation in clockcfgd uses SIOCETHTOOL/ETHTOOL_GET_TS_INFO.
    Tests substitute a dict-backed stub.
    """

    def supports_hw_timestamping(self, ifname):
        raise NotImplementedError

    def get_phc_index(self, ifname):
        """Return int phc_index or None if not available."""
        raise NotImplementedError


def _addr_family(addr_with_prefix):
    """'10.0.0.1/24' -> 'v4'; 'fe80::1/64' -> 'v6'."""
    addr = addr_with_prefix.split('/', 1)[0]
    return 'v6' if ':' in addr else 'v4'


def _port_addresses(snapshot, ifname):
    """Return a set like {'v4', 'v6'} of address families configured on the port."""
    families = set()
    for key in snapshot.get('INTERFACE', {}):
        if isinstance(key, tuple) and len(key) == 2 and key[0] == ifname:
            families.add(_addr_family(key[1]))
    return families


def _ports_sorted(ports):
    return sorted(ports)


def _format_port_list(ports):
    return ','.join(_ports_sorted(ports))


def validate(snapshot, ts_provider=None):
    """Run all rules against the snapshot.

    ts_provider: optional PortTsInfoProvider. When None, runtime rules
    (7-9) are skipped — this lets unit tests cover static rules cleanly
    and lets clockcfgd defer the runtime check to mode != disable.

    Returns list of (rule_id, formatted_message) in deterministic order.
    Empty list means valid.
    """
    failures = []

    clock = snapshot.get('PTP_CLOCK', {}).get('GLOBAL', {})
    ports = snapshot.get('PTP_PORT', {})
    mode = clock.get('mode', 'disable')
    transport = clock.get('network_transport', 'l2')
    cast_mode = clock.get('cast_mode', 'multicast')
    clock_source = clock.get('clock_source', 'ptp')
    client_only = clock.get('client_only', 'true')

    # mode=disable is always valid (validation is short-circuited by caller too,
    # but we honor it here for testability).
    if mode == 'disable':
        return failures

    # --- Rule 1: ordinary-clock requires exactly 1 port ---
    if mode == 'ordinary-clock' and len(ports) != 1:
        failures.append((
            PTP_ERR_OC_REQUIRES_ONE_PORT,
            'mode=ordinary-clock requires exactly 1 PTP port, found {n}: [{lst}]'.format(
                n=len(ports), lst=_format_port_list(ports)),
        ))

    # --- Rule 2: boundary-clock requires at least 2 ports ---
    if mode == 'boundary-clock' and len(ports) < 2:
        failures.append((
            PTP_ERR_BC_REQUIRES_TWO_PORTS,
            'mode=boundary-clock requires at least 2 PTP ports, found {n}: [{lst}]'.format(
                n=len(ports), lst=_format_port_list(ports)),
        ))

    # --- Rule 3: PTP port must not be a VLAN member when transport is not l2 ---
    if transport in ('udpv4', 'udpv6'):
        vlan_members = snapshot.get('VLAN_MEMBER', {})
        for ifname in _ports_sorted(ports):
            for key in vlan_members:
                if isinstance(key, tuple) and len(key) == 2 and key[1] == ifname:
                    failures.append((
                        PTP_ERR_PORT_IN_VLAN_MEMBER,
                        'PTP port {ifname} is a member of VLAN {vlan}, PTP ports must '
                        'not be VLAN members when transport is not l2'.format(
                            ifname=ifname, vlan=key[0]),
                    ))

    # --- Rule 4: PTP port must not be a PortChannel member (any transport) ---
    po_members = snapshot.get('PORTCHANNEL_MEMBER', {})
    for ifname in _ports_sorted(ports):
        for key in po_members:
            if isinstance(key, tuple) and len(key) == 2 and key[1] == ifname:
                failures.append((
                    PTP_ERR_PORT_IN_PORTCHANNEL_MEMBER,
                    'PTP port {ifname} is a member of PortChannel {po}, PTP ports must '
                    'not be PortChannel members'.format(ifname=ifname, po=key[0]),
                ))

    # --- Rules 5/6: transport vs port IP eligibility ---
    for ifname in _ports_sorted(ports):
        families = _port_addresses(snapshot, ifname)
        if transport == 'l2' and families:
            failures.append((
                PTP_ERR_L2_PORT_HAS_IP,
                'network_transport=l2 but port {ifname} has IP configured, '
                'l2 requires non-routed physical front-panel ports'.format(ifname=ifname),
            ))
        elif transport == 'udpv4' and 'v4' not in families:
            failures.append((
                PTP_ERR_UDPV4_PORT_NO_IPV4,
                'network_transport=udpv4 but port {ifname} has no IPv4 address '
                'configured'.format(ifname=ifname),
            ))
        elif transport == 'udpv6' and 'v6' not in families:
            failures.append((
                PTP_ERR_UDPV6_PORT_NO_IPV6,
                'network_transport=udpv6 but port {ifname} has no IPv6 address '
                'configured'.format(ifname=ifname),
            ))

    # --- clock_source=1pps grandmaster invariants (static) ---
    # Re-checked here as defense-in-depth against direct CONFIG_DB writes that
    # bypass the CLI/YANG, so ptp4l is never rendered/started with a topology
    # that contradicts the 1pps grandmaster role (LLD §924 / §948).
    if clock_source == '1pps':
        if client_only == 'true':
            failures.append((
                PTP_ERR_1PPS_CLIENT_ONLY,
                'clock_source=1pps is invalid when client_only=true; the 1pps '
                'grandmaster role requires client_only=false',
            ))
        for ifname in _ports_sorted(ports):
            if ports[ifname].get('role', 'auto') != 'master':
                failures.append((
                    PTP_ERR_1PPS_REQUIRES_MASTER_ROLE,
                    'clock_source=1pps requires every PTP_PORT entry to have '
                    'role=master, port {ifname} currently has role=auto'.format(
                        ifname=ifname),
                ))

    # --- Unicast rules (cast_mode=unicast) ---
    # Defense-in-depth against direct CONFIG_DB writes that bypass the CLI. The
    # first four are config-state self-consistency; PTP_ERR_UNICAST_NO_MASTER is
    # instance-completeness like cardinality. mode=disable already returned above,
    # so all of these only fire when an instance is about to start.
    if cast_mode == 'unicast' and transport == 'l2':
        failures.append((
            PTP_ERR_UNICAST_REQUIRES_UDP,
            'cast_mode=unicast is invalid with network_transport=l2; '
            'unicast requires udpv4 or udpv6',
        ))
    for ifname in _ports_sorted(ports):
        masters = ports[ifname].get('unicast_master') or []
        role = ports[ifname].get('role', 'auto')
        if masters:
            if cast_mode == 'multicast':
                failures.append((
                    PTP_ERR_MASTER_TABLE_REQUIRES_UNICAST,
                    'port {ifname} has unicast master(s) configured but '
                    'cast_mode=multicast'.format(ifname=ifname),
                ))
            if role == 'master':
                failures.append((
                    PTP_ERR_MASTER_PORT_HAS_UNICAST_MASTER,
                    'port {ifname} has role=master but a unicast master is '
                    'configured; a master-role port serves downstream and must '
                    'not contact an upstream master'.format(ifname=ifname),
                ))
            for ip in masters:
                fam = 'v6' if ':' in ip else 'v4'
                if ((transport == 'udpv4' and fam != 'v4') or
                        (transport == 'udpv6' and fam != 'v6')):
                    failures.append((
                        PTP_ERR_MASTER_IP_FAMILY_MISMATCH,
                        'unicast master {ip} on port {ifname} does not match '
                        'network_transport={transport} address family'.format(
                            ip=ip, ifname=ifname, transport=transport),
                    ))
        elif cast_mode == 'unicast' and role == 'auto':
            failures.append((
                PTP_ERR_UNICAST_NO_MASTER,
                'cast_mode=unicast: port {ifname} has role=auto but no unicast '
                'master'.format(ifname=ifname),
            ))

    # --- Rules 7/8/9: runtime port assessment (ETHTOOL/PHC) ---
    if ts_provider is not None and ports:
        phc_indices = set()
        for ifname in _ports_sorted(ports):
            if not ts_provider.supports_hw_timestamping(ifname):
                failures.append((
                    PTP_ERR_PORT_NO_HW_TIMESTAMPING,
                    'PTP port {ifname} does not support hardware timestamping '
                    '(ETHTOOL_GET_TS_INFO)'.format(ifname=ifname),
                ))
                continue
            phc = ts_provider.get_phc_index(ifname)
            if phc is None or phc < 0:
                failures.append((
                    PTP_ERR_PORT_NO_PHC_INDEX,
                    'PTP port {ifname} reports no valid phc_index'.format(ifname=ifname),
                ))
                continue
            phc_indices.add(phc)
        if len(phc_indices) > 1:
            failures.append((
                PTP_ERR_MULTIPLE_PHC,
                'PTP ports resolve to multiple PHC instances; the initial release '
                'supports only single-PHC topologies',
            ))

    return failures


def format_reason(failures):
    """Render a list of failures into the 'msg (rule_id); ...' string
    that goes into STATE_DB.PTP_VALIDATION_TABLE.config_invalid_reason."""
    return '; '.join('{msg} ({rid})'.format(msg=msg, rid=rid) for rid, msg in failures)
