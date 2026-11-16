"""Licensed to the Apache Software Foundation (ASF) under one
or more contributor license agreements.  See the NOTICE file
distributed with this work for additional information
regarding copyright ownership.  The ASF licenses this file
to you under the Apache License, Version 2.0 (the
"License"); you may not use this file except in compliance
with the License.  You may obtain a copy of the License at

  http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing,
software distributed under the License is distributed on an
"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
KIND, either express or implied.  See the License for the
specific language governing permissions and limitations
under the License.    
"""

import sys
from unittest.mock import MagicMock, patch

import pytest  # pyright: ignore noqa

if sys.platform != "linux":
    pytest.skip("systemd-dbus only supported on Linux", allow_module_level=True)

@pytest.fixture
def mock_sdbus():
    with patch("systemd_dbus.manager._sdbus") as mock, \
        patch("systemd_dbus.manager._sdbus.SystemdDBusError"):

        class MockSystemdDBusError(Exception):
            pass

        mock.SystemdDBusError = MockSystemdDBusError
        mock.Bus.return_value = MagicMock()
        mock.container.return_value = ""
        mock.check_dbus_available.return_value = True
        mock.get_unit_property.return_value = "active"
        mock.get_property.return_value = ""

        yield mock

@pytest.fixture
def manager(mock_sdbus):
    from systemd_dbus import SystemdManager

    mock_sdbus.get_property.return_value = ""
    m = SystemdManager()

    m._dbus_available = True
    m._bus = mock_sdbus.Bus.return_value

    yield m

def test_active_true(manager, mock_sdbus):
    mock_sdbus.get_unit_property.return_value = "active"
    assert manager.active("sshd.service") is True

def test_active_false(manager, mock_sdbus):
    mock_sdbus.get_unit_property.return_value = "inactive"
    assert manager.active("sshd.service") is False

def test_appends_service_suffix(manager, mock_sdbus):
    manager.active("sshd")
    mock_sdbus.get_unit_property.assert_called_with(manager._bus, "sshd.service", "ActiveState")

def test_pid_none_less_equal_zero(manager, mock_sdbus):
    mock_sdbus.get_unit_property.return_value = 0
    assert manager.pid("sshd.service") is None

    mock_sdbus.get_unit_property.return_value = -2 
    assert manager.pid("sshd.service") is None

def test_active_raises_on_error(manager, mock_sdbus):
    mock_sdbus.get_unit_property.side_effect = mock_sdbus.SystemdDBusError("Unit not found")
    from systemd_dbus.manager import SystemdError
    with pytest.raises(SystemdError):
        manager.active("nonexistent.service")


# --- start / stop / restart wait for the outcome -------------------------------------------------------------------

class _Clock(object):
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def _state(active, exit_ts, result="success", status="0", sub="running"):
    return {"ActiveState": active, "SubState": sub, "InactiveExitTimestampMonotonic": exit_ts,
            "Result": result, "ExecMainStatus": status}


@pytest.fixture
def dbus_jobs(mock_sdbus):
    """The start/stop/restart functions are looked up when the module is imported: point them at the mock."""
    with patch.dict("systemd_dbus.manager._DBUS_METHODS", {"start_unit": mock_sdbus.start_unit,
                                                            "stop_unit": mock_sdbus.stop_unit,
                                                            "restart_unit": mock_sdbus.restart_unit}):
        yield mock_sdbus


@pytest.fixture
def scripted(manager, dbus_jobs):
    """Feeds _unit_state a sequence of states (the last one repeats) under a fake clock."""
    clock = _Clock()
    states = []

    def unit_state(unit_name):
        return states.pop(0) if len(states) > 1 else states[0]

    with patch("systemd_dbus.manager._now", clock.now), patch("systemd_dbus.manager.time.sleep", clock.sleep), \
            patch.object(manager, "_unit_state", side_effect=unit_state):
        yield manager, states, dbus_jobs


def test_start_waits_until_the_unit_stays_active(scripted):
    from systemd_dbus.manager import SystemdError  # noqa: F401
    manager, states, sdbus = scripted
    states.extend([_state("inactive", "0"), _state("inactive", "0"), _state("activating", "5"), _state("active", "5")])

    manager.start("svc")

    sdbus.start_unit.assert_called_once_with(manager._bus, "svc.service")


def test_start_raises_when_the_unit_fails_after_fork(scripted):
    from systemd_dbus.manager import SystemdError
    manager, states, _ = scripted
    # Type=simple: systemd reports the unit active right after fork, then the child fails (226/NAMESPACE)
    states.extend([_state("failed", "3", "exit-code", "226"), _state("active", "9"),
                   _state("failed", "9", "exit-code", "226")])

    with pytest.raises(SystemdError) as e:
        manager.start("svc")

    assert "failed to start" in str(e.value) and "226" in str(e.value) and "exit-code" in str(e.value)


def test_start_does_not_take_the_previous_failure_for_the_result(scripted):
    manager, states, _ = scripted
    states.extend([_state("failed", "3", "exit-code", "1"), _state("failed", "3", "exit-code", "1"),
                   _state("active", "7")])

    manager.start("svc")


def test_start_times_out_when_the_unit_keeps_restarting(scripted):
    from systemd_dbus.manager import SystemdError
    manager, states, _ = scripted
    states.extend([_state("inactive", "0"), _state("activating", "5", sub="auto-restart")])

    with pytest.raises(SystemdError) as e:
        manager.start("svc", timeout=10)

    assert "did not start within 10 seconds" in str(e.value) and "auto-restart" in str(e.value)


def test_start_accepts_a_finished_oneshot_unit(scripted):
    manager, states, _ = scripted
    states.extend([_state("inactive", "0"), _state("inactive", "5", "success", sub="dead")])

    manager.start("svc")


def test_start_of_an_active_unit_returns_at_once(scripted):
    manager, states, _ = scripted
    states.extend([_state("active", "5")])

    manager.start("svc")


def test_start_without_wait_only_queues_the_job(manager, dbus_jobs):
    with patch.object(manager, "_unit_state", side_effect=AssertionError("must not wait")):
        manager.start("svc", wait=False)
    dbus_jobs.start_unit.assert_called_once()


def test_restart_waits_for_the_new_run(scripted):
    from systemd_dbus.manager import SystemdError
    manager, states, _ = scripted
    # still the old run (same exit timestamp) at first: not yet restarted
    states.extend([_state("active", "5"), _state("active", "5"), _state("deactivating", "5"),
                   _state("failed", "8", "exit-code", "226")])

    with pytest.raises(SystemdError) as e:
        manager.restart("svc")

    assert "failed to restart" in str(e.value)


def test_stop_waits_until_the_unit_is_down(scripted):
    from systemd_dbus.manager import SystemdError
    manager, states, sdbus = scripted
    states.extend([_state("deactivating", "5"), _state("inactive", "5")])
    manager.stop("svc")
    sdbus.stop_unit.assert_called_once_with(manager._bus, "svc.service")

    del states[:]
    states.extend([_state("deactivating", "5", sub="stop-sigterm")])
    with pytest.raises(SystemdError) as e:
        manager.stop("svc", timeout=5)
    assert "did not stop within 5 seconds" in str(e.value)


def test_state_of_an_unloaded_unit_is_inactive(manager, mock_sdbus):
    mock_sdbus.get_unit_property_raw.side_effect = mock_sdbus.SystemdDBusError("GetUnit failed: Unit svc.service not loaded.")

    state = manager._unit_state("svc.service")

    assert state["ActiveState"] == "inactive" and state["InactiveExitTimestampMonotonic"] == "0"


def test_active_is_false_for_an_unloaded_unit(manager, mock_sdbus):
    mock_sdbus.get_unit_property.side_effect = mock_sdbus.SystemdDBusError("GetUnit failed: Unit svc.service not loaded.")

    assert manager.active("svc") is False


def test_state_reads_the_run_timestamp_before_the_state(manager, mock_sdbus):
    read = []
    mock_sdbus.get_unit_property_raw.side_effect = lambda bus, unit, interface, name, dbus_type: read.append(name) or "0"

    manager._unit_state("svc.service")

    assert read.index("InactiveExitTimestampMonotonic") < read.index("ActiveState")
