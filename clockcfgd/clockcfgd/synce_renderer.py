"""synce.conf rendering for clockcfgd.

Loads the Jinja2 template shipped into docker-clock at
/usr/share/sonic/templates/synce.conf.j2 and renders it with a
CONFIG_DB snapshot. Output is written atomically to
/etc/synce/synce.conf so esmcd never sees a partial file. esmcd is a
standalone SyncE daemon (not part of linuxptp), so its config lives
under its own /etc/synce directory; the directory is created by the
docker-clock start.sh bootstrap.

Snapshot shape expected by the template (after _transform_clock):
    {
        'SYNCE_CLOCK': {'GLOBAL': {<field>: <value>, ...}},
        'SYNCE_PORT':  {<ifname>|'external': {<field>: <value>, ...}, ...},
    }

The CONFIG_DB stores network_type as '1' / '2' while esmc-config-format
uses 'option-1' / 'option-2'; that translation happens here so the
template stays a dumb iterator.
"""

import hashlib
import os
import tempfile

from jinja2 import Environment, FileSystemLoader

TEMPLATE_DIR = '/usr/share/sonic/templates'
TEMPLATE_NAME = 'synce.conf.j2'
OUTPUT_PATH = '/etc/synce/synce.conf'

_env = None


def _get_env():
    global _env
    if _env is None:
        _env = Environment(
            loader=FileSystemLoader(TEMPLATE_DIR),
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
    return _env


# CONFIG_DB stores the SyncE network type as '1' / '2' (sonic-synce.yang
# uses these enum values for backward compatibility with vendor configs).
# The first-stage esmcd config file expects 'option-1' / 'option-2'
# (esmc-config-format.md).
_NETWORK_TYPE_MAP = {'1': 'option-1', '2': 'option-2'}


def _transform_clock(clock):
    """Apply CONFIG_DB-to-conf-file value mappings for [global]."""
    out = dict(clock)
    if 'network_type' in out:
        out['network_type'] = _NETWORK_TYPE_MAP.get(out['network_type'], out['network_type'])
    return out


def render(snapshot):
    """Return rendered synce.conf as a string."""
    template = _get_env().get_template(TEMPLATE_NAME)
    clock = snapshot.get('SYNCE_CLOCK', {}).get('GLOBAL', {})
    ports = snapshot.get('SYNCE_PORT', {})
    return template.render(
        SYNCE_CLOCK=_transform_clock(clock),
        SYNCE_PORT=ports,
    )


def content_hash(content):
    """Stable digest used by SynceReconciler to skip no-op restarts."""
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def write_atomic(content, path=OUTPUT_PATH):
    """Write content to path atomically: tempfile in same dir + os.replace."""
    directory = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(prefix='.synce.conf.', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
