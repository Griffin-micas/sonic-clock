"""Unit tests for clockcfgd.synce_validator.

SyncE validation is intentionally thin (see module docstring): clockcfgd
re-checks only the one rule that protects against direct CONFIG_DB writes
bypassing the CLI -- every SYNCE_PORT ifname (except the synthetic 'external'
source) must exist in PORT.
"""

from clockcfgd import synce_validator as sv


def ids(failures):
    return [rid for rid, _msg in failures]


def snap(clock=None, synce_ports=None, port=None):
    return {
        'SYNCE_CLOCK': {'GLOBAL': clock or {}},
        'SYNCE_PORT': synce_ports or {},
        'PORT': port or {},
    }


def test_disable_is_always_valid():
    s = snap(clock={'mode': 'disable'}, synce_ports={'Ethernet99': {}}, port={})
    assert sv.validate(s) == []


def test_port_present_in_port_table_is_valid():
    s = snap(clock={'mode': 'auto'},
             synce_ports={'Ethernet0': {}},
             port={'Ethernet0': {}})
    assert sv.validate(s) == []


def test_external_source_is_exempt_from_port_table_check():
    s = snap(clock={'mode': 'manual'},
             synce_ports={'external': {'priority': '10'}},
             port={})
    assert sv.validate(s) == []


def test_port_absent_from_port_table_rejected():
    s = snap(clock={'mode': 'auto'},
             synce_ports={'Ethernet0': {}, 'Ethernet99': {}},
             port={'Ethernet0': {}})
    failures = ids(sv.validate(s))
    assert failures == [sv.SYNCE_ERR_PORT_NOT_IN_PORT_TABLE]


def test_format_reason_appends_rule_id():
    failures = [('SYNCE_ERR_X', 'bad synce port')]
    assert sv.format_reason(failures) == 'bad synce port (SYNCE_ERR_X)'
