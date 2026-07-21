"""Unit tests for clockcfgd.ptp_validator.

Covers the full Validation Rule Catalog (PTP_LLD.md §477): the six static
rules, the three runtime ETHTOOL/PHC rules, and the two clock_source=1pps
grandmaster invariants (§924 / §948) that clockcfgd re-checks before render.
"""

from clockcfgd import ptp_validator as v


def ids(failures):
    return [rid for rid, _msg in failures]


class StubTs(v.PortTsInfoProvider):
    """Dict-backed PortTsInfoProvider. Defaults: every port supports hw
    timestamping on PHC 0. Override per-port via the `per_port` map."""

    def __init__(self, hw=True, phc=0, per_port=None):
        self._hw = hw
        self._phc = phc
        self._per_port = per_port or {}

    def supports_hw_timestamping(self, ifname):
        return self._per_port.get(ifname, {}).get('hw', self._hw)

    def get_phc_index(self, ifname):
        return self._per_port.get(ifname, {}).get('phc', self._phc)


def snap(clock=None, ports=None, **tables):
    s = {'PTP_CLOCK': {'GLOBAL': clock or {}}, 'PTP_PORT': ports or {}}
    s.update(tables)
    return s


# --- mode=disable short circuit ---

def test_disable_is_always_valid():
    s = snap(clock={'mode': 'disable'}, ports={'Ethernet0': {'role': 'auto'}})
    assert v.validate(s, StubTs()) == []


# --- Rule 1 / 2: cardinality ---

def test_oc_requires_exactly_one_port():
    base = {'mode': 'ordinary-clock', 'network_transport': 'l2'}
    assert v.PTP_ERR_OC_REQUIRES_ONE_PORT in ids(v.validate(snap(base, {})))
    two = {'Ethernet0': {}, 'Ethernet4': {}}
    assert v.PTP_ERR_OC_REQUIRES_ONE_PORT in ids(v.validate(snap(base, two)))
    one = {'Ethernet0': {'role': 'auto'}}
    assert v.PTP_ERR_OC_REQUIRES_ONE_PORT not in ids(v.validate(snap(base, one)))


def test_bc_requires_two_ports():
    base = {'mode': 'boundary-clock', 'network_transport': 'l2'}
    one = {'Ethernet0': {'role': 'auto'}}
    assert v.PTP_ERR_BC_REQUIRES_TWO_PORTS in ids(v.validate(snap(base, one)))
    two = {'Ethernet0': {'role': 'auto'}, 'Ethernet4': {'role': 'auto'}}
    assert v.PTP_ERR_BC_REQUIRES_TWO_PORTS not in ids(v.validate(snap(base, two)))


# --- Rule 3: VLAN membership (udp transports only) ---

def test_vlan_member_rejected_for_udp_transports():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    iface = {('Ethernet0', '10.0.0.1/24'): {}, ('Ethernet4', '10.0.0.2/24'): {}}
    vlan = {('Vlan100', 'Ethernet0'): {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'udpv4'}, ports,
             INTERFACE=iface, VLAN_MEMBER=vlan)
    assert v.PTP_ERR_PORT_IN_VLAN_MEMBER in ids(v.validate(s))


def test_vlan_member_ignored_for_l2():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    vlan = {('Vlan100', 'Ethernet0'): {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports,
             VLAN_MEMBER=vlan)
    assert v.PTP_ERR_PORT_IN_VLAN_MEMBER not in ids(v.validate(s))


# --- Rule 4: PortChannel membership (any transport) ---

def test_portchannel_member_rejected_any_transport():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    po = {('PortChannel1', 'Ethernet0'): {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports,
             PORTCHANNEL_MEMBER=po)
    assert v.PTP_ERR_PORT_IN_PORTCHANNEL_MEMBER in ids(v.validate(s))


# --- Rule 5: l2 port must not carry IP ---

def test_l2_port_with_ip_rejected():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    iface = {('Ethernet0', '10.0.0.1/24'): {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports,
             INTERFACE=iface)
    assert v.PTP_ERR_L2_PORT_HAS_IP in ids(v.validate(s))


# --- Rule 6: udpv4 / udpv6 require matching address family ---

def test_udpv4_requires_ipv4():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'udpv4'}, ports)
    assert v.PTP_ERR_UDPV4_PORT_NO_IPV4 in ids(v.validate(s))
    iface = {('Ethernet0', '10.0.0.1/24'): {}, ('Ethernet4', '10.0.0.2/24'): {}}
    s2 = snap({'mode': 'boundary-clock', 'network_transport': 'udpv4'}, ports,
              INTERFACE=iface)
    assert v.PTP_ERR_UDPV4_PORT_NO_IPV4 not in ids(v.validate(s2))


def test_udpv6_requires_ipv6():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'udpv6'}, ports)
    assert v.PTP_ERR_UDPV6_PORT_NO_IPV6 in ids(v.validate(s))
    iface = {('Ethernet0', 'fe80::1/64'): {}, ('Ethernet4', 'fe80::2/64'): {}}
    s2 = snap({'mode': 'boundary-clock', 'network_transport': 'udpv6'}, ports,
              INTERFACE=iface)
    assert v.PTP_ERR_UDPV6_PORT_NO_IPV6 not in ids(v.validate(s2))


# --- Rules 7/8/9: runtime ETHTOOL / PHC ---

def test_port_without_hw_timestamping_rejected():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    ts = StubTs(per_port={'Ethernet0': {'hw': False}})
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports)
    assert v.PTP_ERR_PORT_NO_HW_TIMESTAMPING in ids(v.validate(s, ts))


def test_port_without_phc_index_rejected():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports)
    assert v.PTP_ERR_PORT_NO_PHC_INDEX in ids(
        v.validate(s, StubTs(per_port={'Ethernet0': {'phc': None}})))
    assert v.PTP_ERR_PORT_NO_PHC_INDEX in ids(
        v.validate(s, StubTs(per_port={'Ethernet0': {'phc': -1}})))


def test_multiple_phc_rejected():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    ts = StubTs(per_port={'Ethernet0': {'phc': 0}, 'Ethernet4': {'phc': 1}})
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports)
    assert v.PTP_ERR_MULTIPLE_PHC in ids(v.validate(s, ts))


def test_runtime_rules_skipped_when_no_ts_provider():
    ports = {'Ethernet0': {}, 'Ethernet4': {}}
    s = snap({'mode': 'boundary-clock', 'network_transport': 'l2'}, ports)
    # ts_provider=None => only static rules run; this config is statically valid.
    assert v.validate(s, None) == []


# --- clock_source=1pps grandmaster invariants ---

def test_1pps_rejects_client_only_true():
    ports = {'Ethernet0': {'role': 'master'}, 'Ethernet4': {'role': 'master'}}
    clock = {'mode': 'boundary-clock', 'network_transport': 'l2',
             'clock_source': '1pps', 'client_only': 'true'}
    assert v.PTP_ERR_1PPS_CLIENT_ONLY in ids(v.validate(snap(clock, ports)))


def test_1pps_rejects_auto_role_port():
    ports = {'Ethernet0': {'role': 'master'}, 'Ethernet4': {'role': 'auto'}}
    clock = {'mode': 'boundary-clock', 'network_transport': 'l2',
             'clock_source': '1pps', 'client_only': 'false'}
    failures = ids(v.validate(snap(clock, ports)))
    assert v.PTP_ERR_1PPS_REQUIRES_MASTER_ROLE in failures
    assert v.PTP_ERR_1PPS_CLIENT_ONLY not in failures


def test_1pps_valid_all_master_client_only_false():
    ports = {'Ethernet0': {'role': 'master'}, 'Ethernet4': {'role': 'master'}}
    clock = {'mode': 'boundary-clock', 'network_transport': 'l2',
             'clock_source': '1pps', 'client_only': 'false'}
    failures = ids(v.validate(snap(clock, ports), StubTs()))
    assert v.PTP_ERR_1PPS_REQUIRES_MASTER_ROLE not in failures
    assert v.PTP_ERR_1PPS_CLIENT_ONLY not in failures


def test_1pps_rules_dormant_in_ptp_mode():
    # role=auto + client_only=true are perfectly legal when clock_source=ptp.
    ports = {'Ethernet0': {'role': 'auto'}, 'Ethernet4': {'role': 'auto'}}
    clock = {'mode': 'boundary-clock', 'network_transport': 'l2',
             'clock_source': 'ptp', 'client_only': 'true'}
    failures = ids(v.validate(snap(clock, ports), StubTs()))
    assert v.PTP_ERR_1PPS_REQUIRES_MASTER_ROLE not in failures
    assert v.PTP_ERR_1PPS_CLIENT_ONLY not in failures


# --- Unicast rules (cast_mode=unicast) ---

def _uni_oc(transport='udpv4', cast='unicast', port=None):
    """OC snapshot with one port and a matching INTERFACE IP so the only
    failures left are the unicast ones under test."""
    ip = '10.0.0.5/24' if transport == 'udpv4' else '2001:db8::5/64'
    iface = {'Ethernet0': {}, ('Ethernet0', ip): {}}
    ports = {'Ethernet0': port if port is not None else {'role': 'auto'}}
    clock = {'mode': 'ordinary-clock', 'network_transport': transport, 'cast_mode': cast}
    return snap(clock, ports, INTERFACE=iface)


def test_unicast_requires_udp():
    s = _uni_oc(transport='l2', port={'role': 'auto', 'unicast_master': ['10.0.0.1']})
    # l2 INTERFACE has an IP, which also trips L2_PORT_HAS_IP; assert our rule is present.
    assert v.PTP_ERR_UNICAST_REQUIRES_UDP in ids(v.validate(s))


def test_master_table_requires_unicast():
    s = _uni_oc(cast='multicast', port={'role': 'auto', 'unicast_master': ['10.0.0.1']})
    assert v.PTP_ERR_MASTER_TABLE_REQUIRES_UNICAST in ids(v.validate(s))


def test_master_port_must_not_have_master():
    # BC with a master-role port that carries a master, plus a valid auto port.
    iface = {'Ethernet0': {}, ('Ethernet0', '10.0.0.5/24'): {},
             'Ethernet4': {}, ('Ethernet4', '10.0.0.6/24'): {}}
    ports = {'Ethernet0': {'role': 'master', 'unicast_master': ['10.0.0.1']},
             'Ethernet4': {'role': 'auto', 'unicast_master': ['10.0.0.2']}}
    clock = {'mode': 'boundary-clock', 'network_transport': 'udpv4',
             'cast_mode': 'unicast', 'client_only': 'false'}
    assert v.PTP_ERR_MASTER_PORT_HAS_UNICAST_MASTER in ids(v.validate(snap(clock, ports, INTERFACE=iface)))


def test_master_ip_family_mismatch():
    s = _uni_oc(transport='udpv4', port={'role': 'auto', 'unicast_master': ['2001:db8::1']})
    assert v.PTP_ERR_MASTER_IP_FAMILY_MISMATCH in ids(v.validate(s))


def test_unicast_no_master_on_auto_port():
    s = _uni_oc(port={'role': 'auto'})
    assert v.PTP_ERR_UNICAST_NO_MASTER in ids(v.validate(s))


def test_unicast_no_master_is_mode_gated():
    # mode=disable: a role=auto port with no master must NOT trip NO_MASTER.
    clock = {'mode': 'disable', 'network_transport': 'udpv4', 'cast_mode': 'unicast'}
    s = snap(clock, {'Ethernet0': {'role': 'auto'}})
    assert v.validate(s, StubTs()) == []


def test_master_role_port_needs_no_master():
    # A role=master port serving downstream needs no master and must not trip NO_MASTER.
    s = _uni_oc(port={'role': 'master'})
    assert v.PTP_ERR_UNICAST_NO_MASTER not in ids(v.validate(s))


def test_valid_unicast_has_no_failures():
    assert v.validate(_uni_oc(port={'role': 'auto', 'unicast_master': ['10.0.0.1']}), StubTs()) == []
    assert v.validate(_uni_oc(transport='udpv6', port={'role': 'auto', 'unicast_master': ['2001:db8::1']}), StubTs()) == []


# --- format_reason wire format ---

def test_format_reason_appends_rule_id():
    failures = [('PTP_ERR_X', 'something bad'), ('PTP_ERR_Y', 'other')]
    assert v.format_reason(failures) == 'something bad (PTP_ERR_X); other (PTP_ERR_Y)'
    assert v.format_reason([]) == ''
