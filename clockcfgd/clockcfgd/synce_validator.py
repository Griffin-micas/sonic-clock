"""SyncE configuration Validation Rule Catalog (clockcfgd side).

Mirrors ptp_validator.py for the SyncE control path. The CLI in
sonic-utilities (config/synce.py) already gates port-add by PORT-table
presence and limits per-port commands to ports that are members of
SYNCE_PORT. This module re-applies the only check that protects against
direct CONFIG_DB writes bypassing the CLI:

  * SYNCE_ERR_PORT_NOT_IN_PORT_TABLE - every SYNCE_PORT|<ifname> (other
    than the synthetic 'external' source) must reference a key that
    exists in PORT.

Other CLI checks (duplicate add, per-port commands on unconfigured ports)
are impossible to violate at the CONFIG_DB level. Per-port VLAN/LAG
membership and hardware capability are intentionally NOT validated for
SyncE; the colleague-owned esmcd will handle those at runtime.

Snapshot format (matches swsscommon.ConfigDBConnector.get_table output):
    {
        'SYNCE_CLOCK': {'GLOBAL': {<field>: <value>, ...}},
        'SYNCE_PORT':  {<ifname>|'external': {<field>: <value>, ...}, ...},
        'PORT':        {<ifname>: {...}, ...},
    }
"""

# Rule IDs - contractual; keep stable for callers parsing reasons.
SYNCE_ERR_PORT_NOT_IN_PORT_TABLE = 'SYNCE_ERR_PORT_NOT_IN_PORT_TABLE'


def _ports_sorted(ports):
    return sorted(ports)


def validate(snapshot):
    """Run SyncE rules against the snapshot.

    Returns list of (rule_id, formatted_message) in deterministic order.
    Empty list means valid.
    """
    failures = []

    clock = snapshot.get('SYNCE_CLOCK', {}).get('GLOBAL', {})
    synce_ports = snapshot.get('SYNCE_PORT', {})
    port_table = snapshot.get('PORT', {})
    mode = clock.get('mode', 'disable')

    # mode=disable is always valid (the caller short-circuits too, but
    # honoring it here keeps the module independently testable).
    if mode == 'disable':
        return failures

    # --- Rule: SYNCE_PORT ifname must exist in PORT table ('external' exempt) ---
    for ifname in _ports_sorted(synce_ports):
        if ifname == 'external':
            continue
        if ifname not in port_table:
            failures.append((
                SYNCE_ERR_PORT_NOT_IN_PORT_TABLE,
                'SyncE port {ifname} is not present in CONFIG_DB.PORT'.format(
                    ifname=ifname),
            ))

    return failures


def format_reason(failures):
    """Render a list of failures into the 'msg (rule_id); ...' string
    that goes into STATE_DB.SYNCE_VALIDATION_TABLE.config_invalid_reason."""
    return '; '.join('{msg} ({rid})'.format(msg=msg, rid=rid) for rid, msg in failures)
