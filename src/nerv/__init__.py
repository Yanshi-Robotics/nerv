"""NERV — a robot and simulation platform for external Agents.

Interface contracts live in :mod:`nerv.nerve`; Brain Core identity and authority in
:mod:`nerv.brain_core`; the host platform in :mod:`nerv.platform`; and simulation
implementations in :mod:`nerv.body`, :mod:`nerv.world`, and :mod:`nerv.runtime`.
"""
from ._version import __version__

__all__ = ["__version__"]
