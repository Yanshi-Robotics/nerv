"""Platform boundary check: retired scripted brains cannot construct a session or world."""
import pytest

from nerv.platform.hub import Nerv
from nerv.platform.session import SessionStore


def test_scripted_brain_walks_one_metre(tmp_path, monkeypatch):
    # Historical scripted brains are no longer an admitted control path. Real
    # locomotion is covered by humanoid-family CPU tests; independent navigation
    # must use an installed candidate and separate external Agent contexts.
    hub = Nerv(store=SessionStore(str(tmp_path / 'sessions')))
    launch = []
    monkeypatch.setattr(hub.launcher, 'ensure_world', lambda *a: launch.append(a))
    with pytest.raises(ValueError, match='retired'):
        hub.new_session('scripted', 'humanoid-unitree-g1', 'apt')
    assert not launch and not hub.store.all()
