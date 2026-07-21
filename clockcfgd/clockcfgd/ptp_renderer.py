"""ptp4l.conf rendering for clockcfgd.

Loads the Jinja2 template shipped into docker-clock at
/usr/share/sonic/templates/ptp4l.conf.j2 and renders it with a
CONFIG_DB snapshot. Output is written atomically to
/etc/linuxptp/ptp4l.conf so ptp4l never sees a partial file. The
/etc/linuxptp directory groups all linuxptp configs (mirrors how
SNMP keeps its config under /etc/snmp) and is created by the
docker-clock start.sh bootstrap.

Snapshot shape expected by the template:
    {
        'PTP_CLOCK': {'GLOBAL': {<field>: <value>, ...}},
        'PTP_PORT':  {<ifname>: {<field>: <value>, ...}, ...},
    }
Other CONFIG_DB tables required by the validator may be present in
the snapshot but are not consumed by the template.
"""

import hashlib
import os
import tempfile

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATE_DIR = '/usr/share/sonic/templates'
TEMPLATE_NAME = 'ptp4l.conf.j2'
OUTPUT_PATH = '/etc/linuxptp/ptp4l.conf'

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


def render(snapshot):
    """Return rendered ptp4l.conf as a string."""
    template = _get_env().get_template(TEMPLATE_NAME)
    return template.render(
        PTP_CLOCK=snapshot.get('PTP_CLOCK', {}),
        PTP_PORT=snapshot.get('PTP_PORT', {}),
    )


def content_hash(content):
    """Stable digest used by Reconciler to skip no-op restarts."""
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def write_atomic(content, path=OUTPUT_PATH):
    """Write content to path atomically: tempfile in same dir + os.replace."""
    directory = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(prefix='.ptp4l.conf.', dir=directory)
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
