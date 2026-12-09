"""HOW THIS MACHINE'S NETWORK REACHES EACH CLUSTER -- checked before any ssh to a login host.

A cluster's login nodes take ssh DIRECTLY from some machines (its site network) and only over a VPN from every
other one. That is a fact of the machine, declared once in its host file of the config source and rendered into
the machine file as ``[hpc.cluster_reach.<cluster>]``::

    [hpc.cluster_reach.<cluster>]
    reach = "vpn"                    # one of REACH: "direct" | "vpn"
    direct = ["host-a", "host-b"]    # the machines that reach it directly (derived by the renderer)

:func:`require` runs before every ssh to a declared cluster's login host (:func:`lab_commons.hpc.cluster.ssh_runner`):
a cluster this machine declares no reach for is REFUSED naming the declaration (:class:`ReachRefused`); a silent host
is reported by :func:`unreachable` by the evidence of :func:`port_answers`: a port 22 that answers names a hung
login node, a silent one on a ``vpn`` machine names the VPN and the direct hosts. A host no declared
cluster lists is not a cluster's and is never checked.
"""

from __future__ import annotations

import socket
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from lab_commons.config import config_path, section

__all__ = [
    'DECLARATION',
    'HUNG_DOOR',
    'REACH',
    'SSH_PORT',
    'TABLE',
    'Reach',
    'ReachRefused',
    'port_answers',
    'require',
    'unreachable',
]

#: How a machine reaches a cluster: ``direct`` -- its login hosts take ssh from this machine's own network;
#: ``vpn`` -- only once the cluster site's VPN is connected.
REACH: Final = ('direct', 'vpn')
#: The machine-file key under ``[hpc]`` holding each cluster's reach.
TABLE: Final = 'cluster_reach'
#: Where the fact is declared: the host file of the config source, rendered into :data:`TABLE`.
DECLARATION: Final = "[dev] hpc_reach in this machine's host file of the config source"
#: The ssh port a login host's TCP answer is probed on, and the seconds that probe waits.
SSH_PORT: Final = 22
_PORT_PROBE_TIMEOUT: Final = 5.0
#: The door of a login host whose port 22 answers but whose ssh login never completes: the node (or its home
#: filesystem) hangs, so neither the network nor the VPN is the cause.
HUNG_DOOR: Final = (
    'the node or its home filesystem is hung: wait and retry later, check the cluster status page, or name another '
    'declared login (`--at <user@host>`, or a grant listing it in its hosts)'
)


class ReachRefused(PermissionError):
    """An ssh to a cluster this machine declares no reach for; the message names the declaration."""


@dataclass(frozen=True)
class Reach:
    """How this machine reaches *cluster*, and the machines that reach it directly."""

    cluster: str
    reach: str
    direct: tuple[str, ...] = ()


def _cluster_of(host: str, hpc: Mapping[str, Any]) -> str | None:
    clusters = hpc.get('clusters', {})
    found = [name for name, table in clusters.items() if isinstance(table, dict) and host in table.get('hosts', ())]
    return found[0] if found else None


def require(dest: str, table: Mapping[str, Any] | None = None) -> Reach | None:
    """How this machine reaches the cluster whose login host *dest* (``[user@]host``) is; ``None``: no cluster's.

    *table* is the machine file's ``[hpc]`` (default: this machine's).

    Raises:
        ReachRefused: *dest* is a declared cluster's login host and this machine declares no reach for it.
        ValueError: the declared reach is not one of :data:`REACH`.

    """
    hpc = section('hpc') if table is None else table
    cluster = _cluster_of(dest.rpartition('@')[2], hpc)
    if cluster is None:
        return None
    row = hpc.get(TABLE, {}).get(cluster)
    if not isinstance(row, dict):
        msg = (
            f'{dest} is a login host of {cluster} and this machine declares no reach for it: declare '
            f'{DECLARATION} = {{ {cluster} = "direct" | "vpn" }} (rendered as {config_path()} '
            f'[hpc.{TABLE}.{cluster}]), then re-render the machine file; no ssh was attempted'
        )
        raise ReachRefused(msg)
    if row.get('reach') not in REACH:
        msg = f'{config_path()} [hpc.{TABLE}.{cluster}] reach = {row.get("reach")!r} is not one of {list(REACH)}'
        raise ValueError(msg)
    return Reach(cluster, row['reach'], tuple(row.get('direct', ())))


def port_answers(host: str) -> bool:
    """Whether *host*'s (``user@`` stripped) ssh port accepts a TCP connection within ``_PORT_PROBE_TIMEOUT``."""
    try:
        with socket.create_connection((host.rpartition('@')[2], SSH_PORT), _PORT_PROBE_TIMEOUT):
            return True
    except OSError:
        return False


def unreachable(reach: Reach | None, said: str, host: str, *, answers: bool | None = None) -> str:
    """What a silent login *host* (``[user@]host``) means, decided by whether its port 22 answers.

    *answers* is that evidence when the caller already has it; ``None`` probes it (:func:`port_answers`). A port that
    answers names a hung login node, whatever the reach; a silent one on a ``vpn`` machine names the VPN and the
    direct hosts; otherwise *said* stands as it is.
    """
    if answers is None:
        answers = port_answers(host)
    if answers:
        return f'{said} -- {host} accepts TCP on port {SSH_PORT} but did not complete an ssh login: {HUNG_DOOR}'
    if reach is None or reach.reach != 'vpn':
        return said
    hosts = ', '.join(reach.direct) or 'none declared'
    return (
        f'{said} -- this machine reaches {reach.cluster} only over VPN: connect the VPN, or run on a direct host '
        f'({hosts})'
    )
