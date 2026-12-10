#
#   hdfc.py (C) 2020-2026, Peter Sulyok
#   smfc package: Supermicro fan control for Linux (home) servers.
#   smfc.HdFc() class implementation.
#
import os
import re
import subprocess
import time
from typing import List, Optional
from pyudev import Context, Devices, DeviceNotFoundByFileError
from smfc.fancontroller import FanController
from smfc.ipmi import Ipmi
from smfc.log import Log
from smfc.config import Config, HdConfig


# Timeout of a single `smartctl` execution (sec). A normal call ends in less than one second, the start of a
# disk from standby takes 10-20 seconds. The timeout stops a `smartctl` that waits for a disk or an HBA that
# does not answer, so that it cannot stop the control loop. It cannot interrupt a command inside the kernel:
# `smartctl` ends only when its current command returns. With `sudo`, the signal reaches `sudo` and not
# `smartctl`, thus a `smartctl` process can stay after the timeout.
SMARTCTL_TIMEOUT: int = 30

# PATCH: directory scanned for disks when `hd_names=` is empty, and the sysfs block device directory.
BY_ID_DIR: str = "/dev/disk/by-id"
SYS_BLOCK_DIR: str = "/sys/block"
# PATCH: `smartctl -n standby` prints this and exits (exit code 2) without touching a disk in STANDBY/SLEEP mode.
SMARTCTL_STANDBY_RE = re.compile(r"Device is in (STANDBY|SLEEP)", re.IGNORECASE)


class DiskStandby(Exception):
    """PATCH: the disk is in STANDBY/SLEEP mode, its temperature was deliberately not read."""


class HdFc(FanController):
    """Class for HD fan controller."""

    config: HdConfig

    # HdFc specific parameters.
    hd_device_names: List[str]          # Device names of the hard disks (e.g. '/dev/disk/by-id/...').

    # Standby guard specific parameters.
    standby_flag: bool                  # The actual state of the whole HD array
    standby_change_timestamp: float     # Timestamp of the latest change in STANDBY mode
    standby_array_states: List[bool]    # Standby states of HDs
    sudo: bool                          # Use `sudo` command

    def __init__(self, log: Log, udevc: Context, ipmi: Ipmi, cfg: HdConfig, sudo: bool) -> None:
        """Initialize the HD fan controller class and raise exception in case of invalid configuration.

        Args:
            log (Log): reference to a Log class instance
            udevc (Context): reference to an udev database connection (instance of Context from pyudev)
            ipmi (Ipmi): reference to an Ipmi class instance
            cfg (HdConfig): HD fan controller configuration
            sudo (bool): sudo flag

        Raises:
            ValueError: invalid configuration parameters (e.g. device not reachable)
        """
        # Store config reference first (required by base class)
        self.config = cfg

        # Early reference to the logger (the base class sets it again), needed for the messages below.
        self.log = log

        # Save HdFc class-specific parameters (validation done in Config).
        # PATCH: if `hd_names=` is empty then all rotational disks are discovered in /dev/disk/by-id.
        self.hd_device_names = list(cfg.hd_names)
        if not self.hd_device_names:
            self.hd_device_names = self.discover_disks()
            if not self.hd_device_names:
                raise ValueError(f"[{cfg.section}] hd_names= is empty and no hard disk was found in {BY_ID_DIR}")
            self.log.msg(Log.LOG_INFO, f"{cfg.section}: hd_names= is empty, discovered {len(self.hd_device_names)} "
                         f"disk(s) in {BY_ID_DIR}")
        # Save sudo flag.
        self.sudo = sudo

        # PATCH: per-disk state, it must exist before the base class reads the temperatures for the first time.
        self._standby = [False] * len(self.hd_device_names)     # Disk is in STANDBY (temperature not read).
        self._missing = [False] * len(self.hd_device_names)     # Disk is unreadable (e.g. removed), excluded.
        self._hd_state = ""                                     # Last logged "no usable temperature" state.

        # Validate that no NVMe devices are listed.
        for name in self.hd_device_names:
            if "nvme" in name.lower():
                raise ValueError(f"NVMe drives are not allowed in [{cfg.section}], use [NVME] instead: '{name}'")

        # Iterate through each disk.
        self.hwmon_path = []
        for name in self.hd_device_names:
            # Find a device in udev database based on disk name.
            # PATCH: a disk that cannot be reached is not a fatal error any more, it is excluded from the
            # temperature calculation until it can be read again (it is polled with `smartctl`).
            try:
                block_dev = Devices.from_device_file(udevc, name)
            except (DeviceNotFoundByFileError, OSError):
                self.log.msg(Log.LOG_ERROR, f"{cfg.section}: disk '{name}' cannot be reached, it is ignored until "
                             f"it appears.")
                self.hwmon_path.append("")
                continue
            # Add the hwmon path string for NVME/SATA/HDD disks or '' for SAS/SCSI disks.
            self.hwmon_path.append(self.get_hwmon_path(udevc, block_dev.parent))

        # Initialize FanController class.
        super().__init__(log, ipmi, cfg.section, len(self.hd_device_names))

        # Read and validate the configuration of standby guard if enabled.
        if self.count == 1:
            self.log.msg(Log.LOG_INFO, "   WARNING: Standby guard is disabled ([HD] count=1")
        if cfg.standby_guard_enabled and self.count > 1:
            self.standby_array_states = [False] * self.count
            # Validate standby_hd_limit against count.
            if cfg.standby_hd_limit < 0:
                raise ValueError("standby_hd_limit < 0")
            if cfg.standby_hd_limit > self.count:
                raise ValueError("standby_hd_limit > count")
            # Get the current power state of the HD array.
            n = self.check_standby_state()
            # Set calculated parameters.
            self.standby_change_timestamp = time.monotonic()
            self.standby_flag = n == self.count

        # Print configuration in CONFIG log level (or higher).
        if self.log.log_level >= Log.LOG_CONFIG:
            self.log.msg(Log.LOG_CONFIG, f"   hd_names = {self.hd_device_names}")
            self.log.msg(Log.LOG_CONFIG, f"   smartctl_path = {self.config.smartctl_path}")
            if self.config.standby_guard_enabled and self.count > 1:
                self.log.msg(Log.LOG_CONFIG, "   Standby guard is enabled:")
                self.log.msg(Log.LOG_CONFIG, f"     standby_hd_limit = {self.config.standby_hd_limit}")
            else:
                self.log.msg(Log.LOG_CONFIG, "   Standby guard is disabled")

    @staticmethod
    def discover_disks(by_id_dir: str = BY_ID_DIR, sys_block_dir: str = SYS_BLOCK_DIR) -> List[str]:
        """PATCH: Discover the rotational hard disks in a `/dev/disk/by-id` directory.

        Every disk has several aliases there (ata-, scsi-, wwn-, ...), only one of them is returned per disk
        (preference: ata-, scsi-, others, wwn-/naa-/eui.). Partitions, md/dm/loop devices, NVMe drives, USB and
        removable devices, and non-rotational drives (SSDs, virtual disks) are skipped.

        Args:
            by_id_dir (str): the by-id directory
            sys_block_dir (str): the sysfs block device directory
        Returns:
            List[str]: sorted list of `/dev/disk/by-id/...` device names (empty if no disk was found)
        """
        best: dict = {}     # kernel device name -> (rank, alias name)

        def rank(alias: str) -> int:
            if alias.startswith("ata-"):
                return 0
            if alias.startswith("scsi-"):
                return 1
            if alias.startswith(("wwn-", "naa.", "eui.")):
                return 3
            return 2

        try:
            aliases = sorted(os.listdir(by_id_dir))
        except OSError:
            return []
        for alias in aliases:
            if re.search(r"-part\d+$", alias) or alias.startswith(("nvme-", "usb-", "md-", "dm-", "lvm-")):
                continue
            dev = os.path.basename(os.path.realpath(os.path.join(by_id_dir, alias)))
            base = os.path.join(sys_block_dir, dev)
            # A whole disk is listed in sysfs block dir (partitions are not) and it has a `device` link (md/dm/loop
            # do not have it).
            if dev.startswith(("nvme", "sr", "md", "dm-", "loop", "zram")):
                continue
            if not os.path.isdir(base) or not os.path.exists(os.path.join(base, "device")):
                continue
            try:
                with open(os.path.join(base, "queue", "rotational"), "r", encoding="UTF-8") as f:
                    rotational = f.read().strip() == "1"
                with open(os.path.join(base, "removable"), "r", encoding="UTF-8") as f:
                    removable = f.read().strip() == "1"
            except OSError:
                continue
            if not rotational or removable:
                continue
            if dev not in best or rank(alias) < best[dev][0]:
                best[dev] = (rank(alias), alias)
        return sorted(os.path.join(by_id_dir, alias) for _, alias in best.values())

    def callback_func(self) -> None:
        """Call-back function to execute standby guard."""
        if self.config.standby_guard_enabled and self.count > 1:
            self.run_standby_guard()

    def device_names(self) -> List[str]:
        """Return per-HD device labels (configured hd_names) matching last_per_device_temps positionally."""
        return list(self.hd_device_names)

    def _exec_smartctl(self, arguments: List[str]) -> subprocess.CompletedProcess:
        """Execute the `smartctl` command.
        Args:
            arguments (List[str]): list of arguments of `smartctl` command
        Returns:
            subprocess.CompletedProcess: result of the executed subprocess
        Raises:
            FileNotFoundError: command not found
            RuntimeError: sudo error, or the command did not finish within `SMARTCTL_TIMEOUT` seconds
        """
        r: subprocess.CompletedProcess
        args: List[str]

        # Execute `smartctl` command.
        # Build argument list.
        args = []
        if self.sudo:
            args.append("sudo")
        args.append(self.config.smartctl_path)
        args.extend(arguments)
        # May raise FileNotFoundError if smartctl is not found.
        try:
            r = subprocess.run(args, check=False, capture_output=True, text=True, timeout=SMARTCTL_TIMEOUT)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"smartctl timed out after {SMARTCTL_TIMEOUT} seconds: {' '.join(args)}") from e
        # In case if sudo return code report execution problem (for smartctl it could be any SMART error)
        if r.returncode != 0 and self.sudo and "sudo" in r.stderr:
            raise RuntimeError(f"sudo error ({r.returncode}): {r.stderr}!")
        return r

    def _get_nth_temp(self, index: int) -> float:
        """Get the temperature of the nth element in the hwmon list. This is a specific implementation for HD
        fan controller.
        Args:
            index (int): index in hwmon list
        Returns:
            float: temperature value
        Raises:
            FileNotFoundError:  file or command cannot be found
            IOError:            file cannot be opened
            ValueError:         invalid temperature value
            IndexError:         invalid index
        """
        value: float = 100  # Read temperature value.

        # Use 'smartctl' command for reading HD temperature in case of empty HWMON path.
        if not self.hwmon_path[index]:
            if hasattr(self, "log") and self.log.log_level >= Log.LOG_DEBUG:
                self.log.msg(Log.LOG_DEBUG, f"HD: using smartctl for {self.hd_device_names[index]}")
            r: subprocess.CompletedProcess  # result of the executed process
            output_lines: List[str]  # Lines of the output text.
            line: str  # One line.
            found: bool  # Temperature value was found.

            # Read disk temperature with calling `smartctl -n standby -a /dev/...` command.
            # PATCH: `-n standby` makes smartctl skip a disk in STANDBY/SLEEP mode instead of waking it up.
            try:
                r = self._exec_smartctl(["-n", "standby", "-a", self.hd_device_names[index]])
                if SMARTCTL_STANDBY_RE.search(str(r.stdout) + str(r.stderr)):
                    raise DiskStandby(self.hd_device_names[index])
                # Parse the output of `smartctl` command.
                output_lines = str(r.stdout).splitlines()
                found = False
                for line in output_lines:
                    # SCSI type of temperature reporting, like:
                    # `Current Drive Temperature:     37 C`
                    if "Current Drive Temperature" in line:
                        value = float(line.split(":")[-1].strip().split()[0])
                        found = True
                        break

                    # pylint: disable=C0301
                    # ATA/SATA type of temperature reporting, like:
                    # `190 Airflow_Temperature_Cel 0x0032   075   045   000    Old_age   Always       -       25`
                    # `194 Temperature_Celsius     0x0002   232   232   000    Old_age   Always       -       28 (Min/Max 17/45)`
                    # Fix issue #76: Number of words in the line is also checked to avoid such a case for SCSI disks:
                    # `Temperature Warning:  Enabled`
                    # pylint: enable=C0301
                    s = line.split()
                    if "Temperature" in line and len(s) >= 9:
                        value = float(s[9])
                        found = True
                        break

                # If we did not find any matching temperature pattern.
                if not found:
                    raise ValueError(
                        f"ERROR: Temperature cannot found in smartctl output "
                        f"(disk={self.hd_device_names[index]})!"
                    )

            except (FileNotFoundError, RuntimeError, ValueError, IndexError) as e:
                raise type(e)(
                    f"ERROR: Cannot read temperature from smartctl "
                    f"(disk={self.hd_device_names[index]})!"
                ) from e

        # Read temperature from a HWMON file.
        else:
            try:
                with open(self.hwmon_path[index], "r", encoding="UTF-8") as f:
                    value = float(f.read()) / 1000
            except (IOError, FileNotFoundError, ValueError, IndexError) as e:
                raise type(e)(f"ERROR: Cannot read temperature from HWMON file "
                              f"(disk={self.hd_device_names[index]})!") from e

        return value

    def _last_known_temp(self, index: int) -> float:
        """PATCH: last known temperature of a disk (0.0 if there is none), used for display only."""
        if index < len(self.last_per_device_temps):
            return self.last_per_device_temps[index]
        return 0.0

    def _log_hd_state(self, state: str, level: int, text: str) -> None:
        """PATCH: log a "no usable temperature" state only when it changes."""
        if state != self._hd_state:
            self._hd_state = state
            self.log.msg(level, text)

    def get_temp(self) -> float:
        """PATCH: aggregated temperature of the disks, tolerant to sleeping and missing disks.

        * A disk in STANDBY/SLEEP mode is not read (no wake-up) and it is left out of the calculation.
        * A failed read reuses the last good value while the `error_tolerance` budget allows it, after that
          the disk is left out of the calculation (instead of stopping the service) and it is tried again at
          every poll, so it comes back automatically.
        * No usable temperature at all: all disks are asleep or removed -> the minimum temperature (lowest fan
          level), disks that exist but cannot be read -> the maximum temperature (fail-safe, highest fan level).

        Returns:
            float: aggregated temperature value (C)
        """
        temps: List[float] = []         # Valid readings used for the calculation.
        per_device: List[float] = []    # Value published for every disk (last known value if not read).

        # Per-disk state is normally created in __init__(), this keeps a controller built without it working.
        if len(getattr(self, "_standby", [])) != self.count:
            self._standby = [False] * self.count
            self._missing = [False] * self.count
            self._hd_state = ""

        for i in range(self.count):
            name = self.hd_device_names[i]
            try:
                temp = self._get_nth_temp(i)
            except DiskStandby:
                if not self._standby[i]:
                    self.log.msg(Log.LOG_INFO, f"{self.name}: disk is in STANDBY, not read ({name})")
                self._standby[i] = True
                self._temp_read_errors[i] = 0
                if self._missing[i]:
                    self._missing[i] = False
                per_device.append(self._last_known_temp(i))
                continue
            except (OSError, ValueError, IndexError, RuntimeError) as e:
                self._standby[i] = False
                self._temp_read_errors[i] += 1
                self._temp_read_errors_total[i] += 1
                errors = self._temp_read_errors[i]
                if (not self._missing[i] and i < len(self.last_per_device_temps)
                        and errors <= self.config.error_tolerance):
                    temp = self.last_per_device_temps[i]
                    self.log.msg(Log.LOG_ERROR, f"{self.name}: temperature read failed, reusing {temp:.1f}C "
                                 f"(device={name}, {errors}/{self.config.error_tolerance}): {e}")
                    temps.append(temp)
                    per_device.append(temp)
                else:
                    if not self._missing[i]:
                        self._missing[i] = True
                        self.log.msg(Log.LOG_ERROR, f"{self.name}: disk is unreadable, excluded from the fan "
                                     f"control until it responds again (device={name}): {e}")
                    per_device.append(self._last_known_temp(i))
                continue
            # Successful read.
            if self._missing[i]:
                self._missing[i] = False
                self.log.msg(Log.LOG_INFO, f"{self.name}: disk is readable again ({name})")
            elif self._standby[i]:
                self.log.msg(Log.LOG_INFO, f"{self.name}: disk woke up from STANDBY ({name})")
            elif self._temp_read_errors[i]:
                self.log.msg(Log.LOG_INFO, f"{self.name}: temperature read recovered after "
                             f"{self._temp_read_errors[i]} failure(s) (device={name})")
            self._standby[i] = False
            self._temp_read_errors[i] = 0
            temps.append(temp)
            per_device.append(temp)

        self.last_per_device_temps = per_device

        if temps:
            self._hd_state = ""
            if len(temps) == 1:
                result = temps[0]
            elif self.config.temp_calc == Config.CALC_MIN:
                result = min(temps)
            elif self.config.temp_calc == Config.CALC_MAX:
                result = max(temps)
            else:
                result = sum(temps) / len(temps)
        elif any(self._missing[i] and os.path.exists(self.hd_device_names[i]) for i in range(self.count)):
            # There are disks that exist but cannot be read: temperature unknown, be safe.
            result = self.config.max_temp
            self._log_hd_state("failsafe", Log.LOG_ERROR,
                               f"{self.name}: no disk temperature can be read, using the maximum temperature "
                               f"({result}C) as a fail-safe")
        else:
            # All disks are asleep or removed: nothing produces heat.
            result = self.config.min_temp
            self._log_hd_state("idle", Log.LOG_INFO,
                               f"{self.name}: all disks are in STANDBY or missing, using the minimum temperature "
                               f"({result}C)")
        if self.log.log_level >= Log.LOG_DEBUG:
            self.log.msg(Log.LOG_DEBUG, f"{self.name}: per-device temps={[f'{t:.1f}' for t in per_device]} "
                         f"used={len(temps)}/{self.count} result={result:.1f}C")
        return result

    def get_standby_state_str(self) -> str:
        """Get a string representing the power state of the HD array with a character.
        Returns:
            str:   standby state string where all HD represented with a character (A-ACTIVE, S-STANDBY)
        """
        result: str = ""  # Result string

        for i in range(self.count):
            if self.standby_array_states[i]:
                result += "S"
            else:
                result += "A"
        return result

    def check_standby_state(self) -> int:
        """Check the actual power state of the HDs in the array and store them in 'standby_states'. The states
        are stored only when all HDs were checked, so a failed check keeps the last known states.

        Returns:
            int:   number of HDs in STANDBY mode
        Raises:
            FileNotFoundError: smartctl command not found
            RuntimeError: sudo error or smartctl timeout
        """
        r: subprocess.CompletedProcess  # Result of the executed process.
        states: List[bool] = []         # New power states of the HDs (True = STANDBY).

        # Check the current power state of the HDs
        for i in range(self.count):
            r = self._exec_smartctl(["-i", "-n", "standby", self.hd_device_names[i]])
            states.append(str(r.stdout).find("STANDBY") != -1)
        self.standby_array_states = states
        self.log.msg(Log.LOG_DEBUG, f"Standby guard: current state is {self.get_standby_state_str()}.")
        return self.standby_array_states.count(True)

    def go_standby_state(self):
        """Put active HDs to STANDBY state in the array (based on the actual state of 'standby_states')."""
        # Iterate through HDs list
        for i in range(self.count):
            # if the HD is ACTIVE
            if not self.standby_array_states[i]:
                # then move it to STANDBY state
                self._exec_smartctl(["-s", "standby,now", self.hd_device_names[i]])
                self.standby_array_states[i] = True

    def run_standby_guard(self):
        """Monitor changes in the power state of an HD array and help them to move to STANDBY state together.
        This feature is implemented in the following way:
            * step 1: Checks the power state of all HDs in array
            * step 2: Check if the array is going to STANDBY (i.e. was ACTIVE before and reached the limit with number
                      of HDs in STANDBY state), put the remaining active members to STANDBY state and log the event
            * step 3: Check if the array is waking up (i.e. was in STANDBY state before and there is any ACTIVE
                      HD(s) in the array) and log the event
        A `smartctl` error (a sudo error or a timeout) is logged and the rest of this run is skipped. The array
        keeps its last known state, and the next run checks the HDs again.
        """
        hds_in_standby: int  # HDDs in standby mode
        hours: float  # Elapsed time in minutes
        cur_time: float  # New timestamp for STANDBY change

        # Step 1: check the current power state of the HD array
        try:
            hds_in_standby = self.check_standby_state()
        except RuntimeError as e:
            self.log.msg(Log.LOG_ERROR, f"Standby guard: cannot check the power state of the HDs: {e}")
            return
        cur_time = time.monotonic()

        # Step 2: check if the array is going to STANDBY state.
        if self.log.log_level >= Log.LOG_DEBUG:
            self.log.msg(Log.LOG_DEBUG, f"Standby guard: standby_flag={self.standby_flag} "
                         f"hds_in_standby={hds_in_standby}/{self.count}")
        if not self.standby_flag and hds_in_standby >= self.config.standby_hd_limit:
            hours = (cur_time - self.standby_change_timestamp) / float(3600)
            self.log.msg(Log.LOG_INFO, f"Standby guard: Status change ACTIVE > STANDBY (after {hours:.1f} hours, "
                         f"{self.get_standby_state_str()})")
            try:
                self.go_standby_state()
            except RuntimeError as e:
                self.log.msg(Log.LOG_ERROR, f"Standby guard: cannot put the HDs to STANDBY state: {e}")
                return
            self.standby_flag = True
            self.standby_change_timestamp = cur_time

        # Step 3: check if the array is waking up.
        elif self.standby_flag and hds_in_standby < self.count:
            hours = (cur_time - self.standby_change_timestamp) / float(3600)
            self.log.msg(Log.LOG_INFO, f"Standby guard: Status change STANDBY > ACTIVE (after {hours:.1f} hours, "
                         f"{self.get_standby_state_str()})")
            self.standby_flag = False
            self.standby_change_timestamp = cur_time


# End.
