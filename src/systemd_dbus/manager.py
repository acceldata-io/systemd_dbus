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
from __future__ import print_function

__lazy_imports__ = ["logging", "os", "re", "subprocess", "sys", "threading", "time", "warnings"]

import logging
import os
import re
import subprocess
import sys
import syslog
import threading
import time
import warnings

from systemd_dbus import _sdbus

logger = logging.getLogger("systemd_dbus:Manager")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
logger.addHandler(handler)
logger.propagate = False


try:
    from resource_management.core import shell
    AMBARI_AVAILABLE = True
except ImportError:
    AMBARI_AVAILABLE = False


_DBUS_METHODS = {
    "start_unit": _sdbus.start_unit,
    "stop_unit": _sdbus.stop_unit,
    "restart_unit": _sdbus.restart_unit,
}


class SystemdError(Exception):
    pass


# time.monotonic does not exist on Python 2
_now = getattr(time, "monotonic", time.time)

# Defaults of start/stop/restart(wait=True): systemd's own start and stop timeouts are 90 s each
DEFAULT_START_TIMEOUT = 120
DEFAULT_STOP_TIMEOUT = 120
# How long a started unit must stay active. A Type=simple service counts as started as soon as its process is
# forked, so a failure before or right after exec (bad ExecStart, 226/NAMESPACE, a crash on start) only shows a
# moment later
DEFAULT_SETTLE = 3
_POLL_INTERVAL = 0.5
# Properties read while waiting, with their D-Bus interface and type, in this order. Each is a separate call, so the
# timestamp of the run comes first: the state read after it belongs to that run or a later one, never an earlier one
_STATE_PROPERTIES = (
    ("InactiveExitTimestampMonotonic", "org.freedesktop.systemd1.Unit", "t"),
    ("ActiveState", "org.freedesktop.systemd1.Unit", "s"),
    ("SubState", "org.freedesktop.systemd1.Unit", "s"),
    ("Result", "org.freedesktop.systemd1.Service", "s"),
    ("ExecMainStatus", "org.freedesktop.systemd1.Service", "i"),
)

class SystemdManager:
    _dbus_available = False

    def __init__(self):
        self._bus = None
        self._dbus_available = SystemdManager._check_dbus() and not self.container()
        if self._dbus_available:
            try:
                self._bus = _sdbus.Bus()
            except _sdbus.SystemdDBusError as e:
                warnings.warn("Failed to connect to D-Bus, falling back to systemctl: {}".format(e), stacklevel=2)

    @classmethod
    def _check_dbus(cls):
        """Check if D-Bus is available and functional. Returns True if available, False if not. Raises SystemdError for unexpected errors.
        """
        try:
            return _sdbus.check_dbus_available()
        except (RuntimeError, _sdbus.SystemdDBusError) as e:
            warnings.warn("D-Bus unavailable, falling back to systemctl: {}".format(e), stacklevel=2)
            return False

    def connected(self):
        """Check to see if we're currently connected to the System Bus"""
        if self._bus is not None:
            return _sdbus.ping_dbus(self._bus)

        return False

    def close(self):
        """A function to manually close the dbus connection. Will automatically be called when the class is garbage collected."""
        if self._bus is not None:
            try:
                self._bus.__exit__(None, None, None)
            except Exception:
                logger.warning("Exception occurred while closing D-Bus connection in close()", exc_info=True)
                pass
            finally:
                self._bus = None

    def __enter__(self): 
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            print("Exception '{}' occurred while closing D-Bus connection: {}.".format(exc_type, exc_value), file=sys.stderr)
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            logger.warning("Exception occurred while closing D-Bus connection in __del__", exc_info=True)
            pass

    def _call(self, fn_name, unit_name):
        """Generic caller for start, stop, and restart."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if self._dbus_available and self._bus is not None:
            try:
                fn = _DBUS_METHODS.get(fn_name)
                if fn is None:
                    raise SystemdError("Unsupported D-Bus method: {}".format(fn_name))
                fn(self._bus, unit_name)
            except _sdbus.SystemdDBusError as e:
                msg = str(e)
                msg_lower = msg.lower()
                if "denied" in msg_lower or "interactive authentication" in msg_lower:
                    warnings.warn("D-Bus permission denied for {}, attempting fallback".format(fn_name), stacklevel=2)
                    self._fallback_call(fn_name, unit_name)
                    return
                raise SystemdError("{0} failed for {1!r}: {2}".format(fn_name, unit_name, msg))
        else:
            self._fallback_call(fn_name, unit_name)

    def _fallback_call(self, fn_name, unit_name, timeout = 30,
                       additional_args = None):
        """Fallback implementation using systemctl command. 
        This is automatically run if DBus is not enabled, or some types of 
        errors occur when running throug DBus."""
        replaced_fn_name = fn_name.replace("_unit", "")
        command = ["systemctl", replaced_fn_name, unit_name]
        if additional_args:
            command.extend(additional_args)
        if AMBARI_AVAILABLE:
            code, _, stderr = shell.checked_call(
                tuple(command),
                sudo=True,
                stderr=subprocess.PIPE,
                quiet=True,
            )
            if code != 0:
                raise SystemdError(
                    "systemctl {0!r} failed for {1!r} through Ambari: {2}".format(replaced_fn_name, unit_name, stderr.strip())
                )
        else:
            result = _run_with_timeout(command, timeout)
            if result is None:
                raise SystemdError(
                    "systemctl {0!r} timed out after {1} seconds for {2!r}".format(replaced_fn_name, timeout, unit_name)
                )
            if result[2] != 0:
                raise SystemdError(
                    "systemctl {!r} failed for {!r}: {}".format(replaced_fn_name, unit_name, result[1].decode().strip())
                )

    def _fallback_with_stdout(self, fn_name, unit_name, timeout = 30,
                              additional_args = None):
        """Fallback implementation using systemctl command. 
        This is automatically run if DBus is not enabled, or some types of 
        errors occur when running throug DBus. Also returns stdout."""

        replaced_fn_name = fn_name.replace("_unit", "")
        command = ["systemctl", replaced_fn_name, unit_name]
        if additional_args:
            command.extend(additional_args)
        if AMBARI_AVAILABLE:
            code, stdout, stderr = shell.checked_call(
                tuple(command),
                sudo=True,
                stderr=subprocess.PIPE,
                quiet=True,
            )
            if code != 0:
                raise SystemdError(
                    "systemctl {!r} failed for {!r} through Ambari: {}".format(replaced_fn_name, unit_name, stderr.decode().strip())
                )
            return stdout.strip()
        else:
            result = _run_with_timeout(command, timeout)
            if result is None:
                raise SystemdError(
                    "systemctl {!r} timed out after {} seconds for {!r}".format(replaced_fn_name, timeout, unit_name)
                )
            if result[2] != 0:
                raise SystemdError("systemctl {!r} failed for {!r}: {}".format(replaced_fn_name, unit_name, result[1].decode().strip()))

            return result[0].strip()

    def _get_property(self, destination, path, interface,
                      property, dbus_type):
        """Get a property value from DBus."""
        try:
            return _sdbus.get_property(self._bus, destination, path, interface,
                                       property, dbus_type)
        except _sdbus.SystemdDBusError as e:
            raise SystemdError("Failed to get {!r}: {}".format(property, e))

    def get_unit_property(self, unit_name, property_name):
        """Get a known property of a systemd unit, such as ActiveState or MainPID. The .service suffix is optional."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if not self._dbus_available:
            raise SystemdError("D-Bus unavailable - get_unit_property requires D-Bus")
        try:
            return _sdbus.get_unit_property(self._bus, unit_name, property_name)
        except _sdbus.SystemdDBusError as e:
            raise SystemdError("Failed to get {} for {!r}: {}".format(property_name, unit_name, e))

    def get_unit_property_raw(self, unit_name, interface, property_name, dbus_type):
        """Get any property of a systemd unit, specifying the interface and type
        explicitly. Use get_unit_property for known properties instead."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if not self._dbus_available:
            raise SystemdError("D-Bus unavailable - get_unit_property_raw requires D-Bus")
        try:
            return _sdbus.get_unit_property_raw(
                self._bus, unit_name, interface, property_name, dbus_type
            )
        except _sdbus.SystemdDBusError as e:
            raise SystemdError(
                "Failed to get {}/{} for {!r}: {}".format(
                    interface, property_name, unit_name, e
                )
            )

    def daemon_reload(self):
        """Reload the systemd daemon to pick up any changes to unit files."""
        if self._dbus_available:
            try:
                _sdbus.daemon_reload(self._bus)
            except _sdbus.SystemdDBusError as e:
                msg = str(e)
                if "Interactive authentication" in msg:
                    warnings.warn("D-Bus permission denied for daemon_reload, attempting fallback", stacklevel=2)
                    self._fallback_reload()
                    return
                raise SystemdError("Systemd daemon reload failed: {}".format(msg))
        else:
            self._fallback_reload()

    def _fallback_reload(self, timeout = 30):
        """Fallback implementation of daemon reload using systemctl command. This is automatically run if DBus is not enabled, or if permission is denied when attempting to reload through DBus.
        """
        if AMBARI_AVAILABLE:
            code, _, stderr = shell.checked_call(
                ("systemctl", "daemon-reload"),
                sudo=True,
                stderr=subprocess.PIPE,
                quiet=True,
            )
            if code != 0:
                raise SystemdError(
                    "systemctl daemon-reload failed through Ambari: {}".format(stderr.decode().strip())
                )
        else:
            try:
                process = subprocess.Popen(["systemctl", "daemon-reload"],
                                           stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
            except OSError as e:
                raise SystemdError("Failed to execute systemctl command: {}".format(e))
            try:
                _, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as e:
                process.kill()
                _, stderr = process.communicate()
                raise SystemdError(
                    "systemctl daemon-reload timed out after {} seconds".format(timeout)
                )
            if process.returncode != 0:
                raise SystemdError(
                    "systemctl daemon-reload failed: {}".format(stderr.decode().strip())
                )

    def start(self, unit_name, wait=True, timeout=DEFAULT_START_TIMEOUT, settle=DEFAULT_SETTLE):
        """Start a systemd unit. The .service suffix is optional.

        Over D-Bus, StartUnit only queues a job. With wait (the default) this returns once the unit has started and
        stayed active for `settle` seconds, and raises SystemdError when it fails, or has not started within
        `timeout` seconds. With wait=False it returns as soon as the job is queued."""
        unit_name = _service(unit_name)
        before = self._unit_state(unit_name) if wait else None
        self._call("start_unit", unit_name)
        if wait and before["ActiveState"] not in ("active", "reloading"):
            # an active unit is left alone by StartUnit: nothing to wait for
            self._wait_started(unit_name, before, "start", timeout, settle)

    def stop(self, unit_name, wait=True, timeout=DEFAULT_STOP_TIMEOUT):
        """Stop a systemd unit. The .service suffix is optional.

        With wait (the default) this returns once the unit is no longer running, and raises SystemdError when it
        is still running after `timeout` seconds. With wait=False it returns as soon as the job is queued."""
        unit_name = _service(unit_name)
        self._call("stop_unit", unit_name)
        if wait:
            self._wait_stopped(unit_name, timeout)

    def restart(self, unit_name, wait=True, timeout=DEFAULT_STOP_TIMEOUT + DEFAULT_START_TIMEOUT,
                settle=DEFAULT_SETTLE):
        """Restart a systemd unit. The .service suffix is optional. Waits like start()."""
        unit_name = _service(unit_name)
        before = self._unit_state(unit_name) if wait else None
        self._call("restart_unit", unit_name)
        if wait:
            self._wait_started(unit_name, before, "restart", timeout, settle)

    def _unit_state(self, unit_name):
        """ActiveState, SubState, InactiveExitTimestampMonotonic, Result and ExecMainStatus of a unit, as strings."""
        if self._dbus_available and self._bus is not None:
            try:
                return dict((name, str(_sdbus.get_unit_property_raw(self._bus, unit_name, interface, name, dbus_type)))
                            for name, interface, dbus_type in _STATE_PROPERTIES)
            except _sdbus.SystemdDBusError as e:
                if _not_loaded(e):
                    # systemd unloads inactive units nothing refers to: such a unit is inactive and never started
                    return {"ActiveState": "inactive", "SubState": "dead", "InactiveExitTimestampMonotonic": "0",
                            "Result": "", "ExecMainStatus": ""}
                raise SystemdError("Failed to read the state of {!r}: {}".format(unit_name, e))
        args = ["--no-pager"]
        for name, _, _ in _STATE_PROPERTIES:
            args.append("--property=" + name)
        raw = self._fallback_with_stdout("show", unit_name, additional_args=args, timeout=10)
        if isinstance(raw, bytes):
            raw = raw.decode()
        state = dict((name, "") for name, _, _ in _STATE_PROPERTIES)
        for line in raw.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                if key in state:
                    state[key] = value.strip()
        return state

    def _wait_started(self, unit_name, before, verb, timeout, settle):
        """Wait until the unit has left the inactive state it was in before the request (systemd sets a new
        InactiveExitTimestamp) and then stayed active for `settle` seconds."""
        deadline = _now() + timeout
        active_since = None
        while True:
            state = self._unit_state(unit_name)
            started = state["InactiveExitTimestampMonotonic"] != before["InactiveExitTimestampMonotonic"]
            active_state = state["ActiveState"]
            if started and active_state == "inactive" and state["Result"] == "success":
                return  # a oneshot unit that has done its work
            if started and active_state in ("failed", "inactive"):
                raise SystemdError(
                    "{} failed to {}: ActiveState={}, Result={}, ExecMainStatus={}. See: journalctl -u {}".format(
                        unit_name, verb, active_state, state["Result"] or "-", state["ExecMainStatus"] or "-",
                        unit_name))
            if started and active_state == "active":
                if active_since is None:
                    active_since = _now()
                if _now() - active_since >= settle:
                    return
            else:
                active_since = None
            if _now() >= deadline:
                raise SystemdError(
                    "{} did not {} within {} seconds: ActiveState={}, SubState={}. See: journalctl -u {}".format(
                        unit_name, verb, timeout, active_state, state["SubState"], unit_name))
            time.sleep(_POLL_INTERVAL)

    def _wait_stopped(self, unit_name, timeout):
        deadline = _now() + timeout
        while True:
            state = self._unit_state(unit_name)
            if state["ActiveState"] in ("inactive", "failed"):
                return
            if _now() >= deadline:
                raise SystemdError(
                    "{} did not stop within {} seconds: ActiveState={}, SubState={}. See: journalctl -u {}".format(
                        unit_name, timeout, state["ActiveState"], state["SubState"], unit_name))
            time.sleep(_POLL_INTERVAL)

    def enable(self, unit_name):
        """Enable a systemd unit. Returns a list of (type, symlink, dest) changes made."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if self._dbus_available:
            try:
                _, changes = _sdbus.enable_unit(self._bus, unit_name)
                return changes
            except _sdbus.SystemdDBusError as e:
                raise SystemdError("enable_unit failed for {!r}: {}".format(unit_name, e))
        else:
            self._fallback_call("enable_unit", unit_name)
            return []

    def disable(self, unit_name):
        """Disable a systemd unit. Returns a list of (type, symlink, dest) changes made."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if self._dbus_available:
            try:
                return _sdbus.disable_unit(self._bus, unit_name)
            except _sdbus.SystemdDBusError as e:
                raise SystemdError("disable_unit failed for {!r}: {}".format(unit_name, e))
        else:
            self._fallback_call("disable_unit", unit_name)
            return []

    def version(self):
        """Get the systemd version. Returns None if D-Bus is unavailable."""
        if not self._dbus_available:
            return None
        val = self._get_property(
            "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "Version",
            "s",
        )
        if not isinstance(val, str):
            raise SystemdError("Unexpected type for systemd Version property: {}".format(type(val)))
        m = re.search(r"^([0-9]+)", val)
        return int(m.group(0)) if m else None

    def timezone(self):
        """Get the system timezone. Returns None if D-Bus is unavailable."""
        if not self._dbus_available or not self._bus:
            return None
        return self._get_property(
            "org.freedesktop.timedate1",
            "/org/freedesktop/timedate1",
            "org.freedesktop.timedate1",
            "Timezone",
            "s",
        )

    def active(self, unit_name):
        """Check if a systemd unit is active (running)"""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if self._dbus_available:
            try:
                active_state = _sdbus.get_unit_property(self._bus, unit_name, "ActiveState")
                return active_state == "active"
            except _sdbus.SystemdDBusError as e:
                if _not_loaded(e):
                    return False  # systemd unloads stopped units nothing refers to
                raise SystemdError("Failed to get ActiveState for {!r}: {}".format(unit_name, e))
        else:
            return self._fallback_active(unit_name)

    def _fallback_active(self, unit_name, timeout=10):
        result = _run_with_timeout(["systemctl", "is-active", unit_name], timeout)
        if result is None:
            raise SystemdError("systemctl is-active timed out after {} seconds for {!r}".format(timeout, unit_name))
        return result[2] == 0


    def pid(self, unit_name):
        """Get the main PID of a systemd unit. Returns None if not running."""
        unit_name = unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)
        if not self._dbus_available:
            raw = self._fallback_with_stdout(
                "show", unit_name,
                additional_args=["--property=MainPID", "--no-pager"],
                timeout=10,
            ).decode()
            if not raw or "=" not in raw:
                return None
            try:
                pid = int(raw.split("=", 1)[1])
                return pid if pid != 0 else None
            except ValueError as e:
                raise SystemdError(
                    "Failed to parse PID from systemctl output: {!r}. Error: {}".format(raw, e)
                )

        try:
            # This should only ever return a number that can fit into an int, but because of the Python 2 api, 
            # can return as a long. If we convert it to an int that can be used by an external process.
            pid = int(_sdbus.get_unit_property(self._bus, unit_name, "MainPID"))
            return pid if pid > 0 else None
        except _sdbus.SystemdDBusError as e:
            raise SystemdError("Failed to get MainPID for {!r}: {}".format(unit_name, e))
        except ValueError as e:
            raise SystemdError("MainPID for {!r} not a valid number: {}. This is likely a bug in the c code".format(unit_name, e))

    def virtualization(self):
        """Returns None if it is not running in some virtualization, or a string identifying the type if it is"""
        if self._dbus_available:
            try:
                val = _sdbus.get_property(
                    self._bus,
                    "org.freedesktop.systemd1",
                    "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager",
                    "Virtualization",
                    "s",
                )
                return val if val else None
            except _sdbus.SystemdDBusError as e:
                raise SystemdError("Failed to get virtualization property: {}".format(e))

        else:
            return None

    def container(self, timeout=5):
        # systemd-detect-virt is probably the best way to figure out if we're in a container.
        # It does a lot of different things to try to determine if it's running in a container and is more
        # reliable than checking the dbus property
        if _which("systemd-detect-virt"):
            try:
                result = _run_with_timeout(["systemd-detect-virt", "--container"], timeout)
                if result is None:
                    warnings.warn("systemd-detect-virt timed out after {} seconds, falling back to other methods".format(timeout), stacklevel=2)
                elif result[2] == 0:
                    out = result[0].decode().strip()
                    if out == "none":
                        return None
                    return out or None
            except OSError as e:
                logger.warning("Failed to execute systemd-detect-virt: {}".format(e))


        try:
            if os.path.exists("/run/systemd/container"):
                with open("/run/systemd/container") as f:
                    val = f.read().strip()
                    return val if val else None
        except OSError:
            logger.warning("Failed to read /run/systemd/container to detect container type")


        # Absolute last resort - if we still can't detect anything, we're probably not in a container
        try:
            container_types = {
                    "docker", "lxc", "lxc-libvirt", "lxc-oci", "rkt", "systemd-nspawn", "podman", "wsl", "proot", "pouch",
            }

            if os.path.exists("/proc/1/cgroup"):
                with open("/proc/1/cgroup") as f:
                    cgroup = f.read().strip()
                    if "kubepods" in cgroup:
                        return "kubernetes"
                    elif cgroup in container_types:
                        return cgroup
        except OSError:
            logger.warning("Failed to read /proc/1/cgroup to detect container type")

        return None

    def log(self, message, log_level=syslog.LOG_INFO):
        """Log a message to syslog, which should log to journald. 
        Valid log levels can be found in the syslog module.
        By default, it is set to LOG_INFO.
        """
        syslog.syslog(log_level, message)


def _not_loaded(error):
    """GetUnit answers NoSuchUnit ("Unit x.service not loaded.") for a unit systemd has not loaded or has unloaded."""
    return "not loaded" in str(error) or "NoSuchUnit" in str(error)


def _service(unit_name):
    return unit_name if unit_name.endswith(".service") else "{}.service".format(unit_name)


def _run_with_timeout(cmd, timeout):
    # type: (list[str], int) -> tuple[bytes, bytes, int] | None

    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    timed_out = {"value": False}
    def _kill():
        timed_out["value"] = True
        process.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    try:
        stdout, stderr = process.communicate()
    finally:
        timer.cancel()

    if timed_out["value"]:
        return None

    return stdout, stderr, process.returncode

def _which(cmd):
    # (str) -> str | None
    """Python 2/3 compatible way to find if an executable is in the PATH."""
    if sys.version_info[0] < 3:
        from distutils.spawn import find_executable
        loc = find_executable(cmd)
    else:
        from shutil import which
        loc = which(cmd)

    return loc
