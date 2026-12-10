#
#   promqlfc.py (C) 2026, Timothy Lusk (fork), based on smfc by Peter Sulyok
#   smfc package: Supermicro fan control for Linux (home) servers.
#   smfc.PromqlFc() class implementation.
#
import http.client
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple
from smfc.config import Config, PromqlConfig
from smfc.fancontroller import FanController
from smfc.ipmi import Ipmi
from smfc.log import Log

# Maximum size of an HTTP response body (bytes). A temperature query returns a few small series.
MAX_RESPONSE_SIZE: int = 1024 * 1024

# One result item of an instant query: (labels, sample value, evaluation timestamp reported by the server).
Sample = Tuple[Dict[str, str], float, float]


class PromqlFc(FanController):
    """Class for PromQL fan controller.

    The temperature(s) are the result of a PromQL instant query sent to a Prometheus-compatible server
    (Prometheus, VictoriaMetrics, ...). Every series returned by the query is one temperature (in C), and the
    configured `temp_calc` (min/avg/max) combines them. The query decides what is measured: a CPU sensor of a
    BMC, a set of disks, a room temperature, anything that the server stores.

    Series that are not usable are omitted from the calculation:
      * a sample older than `max_age` (checked with a second `timestamp(<query>)` query),
      * a value that is not a finite number.
    If no series is usable (empty result, or the server cannot be reached) the controller *holds* the fan level for
    `error_tolerance` polls. If there is still no data after that, `no_data=max` (default) applies the maximum fan
    level of the section (`no_data=hold` keeps holding). Usable data end the fail-safe at once. Before the first
    successful read nothing has been applied yet.

    To make the query tolerant to gaps in the stored data (e.g. a collector that writes every 5 minutes), let the
    query look back in time instead of using `max_age`: `last_over_time(<selector>[10m])` returns the last sample
    of every series within the window, so the window is the maximum age. `max_age` is an optional extra check
    for plain selectors (and for `last_over_time` of a selector on VictoriaMetrics). Its value must be larger than
    the collection interval plus the collection delay, and the reported age of an aggregating query cannot be
    trusted, so use `max_age=0` for such a query.
    """

    config: PromqlConfig

    # PromqlFc specific parameters.
    series_labels: List[str]        # Labels of the series used in the last successful read
    _state: str                     # Last logged "no usable data" reason (to log only changes)
    _omitted: str                   # Last logged list of omitted series (to log only changes)
    _no_data_polls: int             # Consecutive polls without usable data

    def __init__(self, log: Log, ipmi: Ipmi, cfg: PromqlConfig) -> None:
        """Initialize the PromQL fan controller class.

        A server that cannot be reached at startup is not an error: the controller holds (see class description)
        and keeps polling.

        Args:
            log (Log): reference to a Log class instance
            ipmi (Ipmi): reference to an Ipmi class instance
            cfg (PromqlConfig): PromQL fan controller configuration
        """
        # Store config reference first (required by base class)
        self.config = cfg
        self.hwmon_path = []            # No hwmon files, but the base class expects the attribute.
        self.series_labels = []
        self._state = ""
        self._omitted = ""
        self._no_data_polls = 0
        self.log = log                  # Needed by get_temp() that the base class calls during initialization.

        # Initialize FanController class (the number of devices changes at runtime with the series count).
        super().__init__(log, ipmi, cfg.section, 1)

        # Print configuration in CONFIG log level (or higher).
        if self.log.log_level >= Log.LOG_CONFIG:
            self.log.msg(Log.LOG_CONFIG, f"   url = {cfg.url}")
            self.log.msg(Log.LOG_CONFIG, f"   query = {cfg.query}")
            self.log.msg(Log.LOG_CONFIG, f"   timeout = {cfg.timeout}")
            self.log.msg(Log.LOG_CONFIG, f"   max_age = {cfg.max_age}")
            self.log.msg(Log.LOG_CONFIG, f"   no_data = {cfg.no_data}")

    def device_names(self) -> List[str]:
        """Return labels of the series of the last successful read, matching last_per_device_temps."""
        return list(self.series_labels)

    def _http_query(self, expression: str) -> List[Sample]:
        """Send a PromQL instant query and return the result.

        Args:
            expression (str): PromQL expression

        Returns:
            List[Sample]: one (labels, value, evaluation timestamp) tuple per returned series

        Raises:
            OSError: network error, timeout or HTTP error
            ValueError: the response is not a valid successful instant query result
        """
        url = f"{self.config.url}/api/v1/query?{urllib.parse.urlencode({'query': expression})}"
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        # The URL scheme is validated (http/https only) in Config.
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as response:  # nosec B310
                body = response.read(MAX_RESPONSE_SIZE + 1)
        except urllib.error.HTTPError as e:
            e.close()       # An HTTPError is also the response: release its socket right away.
            raise
        if len(body) > MAX_RESPONSE_SIZE:
            raise ValueError("response is too big")
        try:
            doc = json.loads(body)
            if doc["status"] != "success":
                raise ValueError(f"query failed: {doc.get('error', doc['status'])}")
            result_type = doc["data"]["resultType"]
            result = doc["data"]["result"]
            if result_type == "scalar":
                result = [{"metric": {}, "value": result}]
            elif result_type != "vector":
                raise ValueError(f"unsupported result type '{result_type}' (a query must return a vector)")
            return [(dict(item["metric"]), float(item["value"][1]), float(item["value"][0])) for item in result]
        except (KeyError, IndexError, TypeError) as e:
            raise ValueError(f"unexpected response format: {e!r}") from e

    @staticmethod
    def _label_key(labels: Dict[str, str]) -> Tuple[Tuple[str, str], ...]:
        """Identity of a series: its labels without the metric name (timestamp() drops the name)."""
        return tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))

    def _read_series(self) -> List[Tuple[Dict[str, str], float]]:
        """Run the query and keep the usable series (finite value, not older than max_age).

        Returns:
            List[Tuple[Dict[str, str], float]]: (labels, temperature) of the usable series

        Raises:
            OSError: network error, timeout or HTTP error
            ValueError: invalid response
        """
        samples = self._http_query(self.config.query)
        ages: Dict[Tuple[Tuple[str, str], ...], float] = {}
        if self.config.max_age > 0 and samples:
            # `timestamp()` gives the time of the sample itself. The age is measured against the evaluation time
            # reported by the server, so a clock difference between this host and the server does not matter.
            for labels, sample_time, eval_time in self._http_query(f"timestamp({self.config.query})"):
                ages[self._label_key(labels)] = eval_time - sample_time

        usable: List[Tuple[Dict[str, str], float]] = []
        omitted: List[str] = []
        for labels, value, _ in samples:
            name = self._series_name(labels)
            if not math.isfinite(value):
                omitted.append(f"{name} (value {value})")
                continue
            if self.config.max_age > 0:
                age = ages.get(self._label_key(labels))
                if age is None:
                    omitted.append(f"{name} (age unknown)")
                    continue
                if age > self.config.max_age:
                    omitted.append(f"{name} (sample is {age:.0f}s old)")
                    continue
            usable.append((labels, value))
        omitted_text = "; ".join(sorted(omitted))
        if omitted_text != self._omitted:
            self._omitted = omitted_text
            if omitted_text:
                self.log.msg(Log.LOG_INFO, f"{self.name}: omitted series: {omitted_text}")
            else:
                self.log.msg(Log.LOG_INFO, f"{self.name}: all series are usable again")
        return usable

    @staticmethod
    def _series_name(labels: Dict[str, str]) -> str:
        """Readable name of a series built from all its labels."""
        text = ",".join(f"{k}={v}" for k, v in sorted(labels.items()) if k != "__name__")
        return text if text else labels.get("__name__", "value")

    def _log_state(self, state: str, level: int, text: str) -> None:
        """Log a state only when it differs from the last logged one (the same problem is not repeated)."""
        if state != self._state:
            self._state = state
            self.log.msg(level, text)

    def _series_labels(self, series: List[Tuple[Dict[str, str], float]]) -> List[str]:
        """Short unique labels for the series: only the labels that differ among them (all labels if one)."""
        if len(series) == 1:
            return [self._series_name(series[0][0])]
        keys = {k for labels, _ in series for k in labels if k != "__name__"}
        differing = sorted(k for k in keys if len({labels.get(k) for labels, _ in series}) > 1)
        return [",".join(f"{k}={labels.get(k, '')}" for k in differing) or self._series_name(labels)
                for labels, _ in series]

    def _no_data(self, error: Optional[Exception]) -> Optional[float]:
        """Handle a poll without any usable series.

        The fan level is held for `error_tolerance` polls. After that, `no_data=max` returns the highest
        temperature of the LUT, so the controller applies its maximum fan level, `no_data=hold` keeps holding.

        Args:
            error (Optional[Exception]): the error of the query, None if it succeeded with no usable series

        Returns:
            Optional[float]: temperature to use (the maximum one for the fail-safe), or None to hold the level
        """
        self._no_data_polls += 1
        reason = f"query failed: {error}" if error is not None else "the query returned no usable temperature"
        if self.config.no_data == "max" and self._no_data_polls > self.config.error_tolerance:
            self._log_state("failsafe", Log.LOG_ERROR,
                            f"{self.name}: {reason}; no usable data for {self._no_data_polls} polls, "
                            f"applying the maximum fan level")
            return 100.0    # The last entry of the 101-element LUT (levels_lut may not exist yet at startup).
        self._log_state("hold", Log.LOG_ERROR, f"{self.name}: {reason}, holding the fan level")
        return None

    def get_temp(self) -> Optional[float]:
        """Get the aggregated temperature of the usable series using the configured calculation method.

        Returns:
            Optional[float]: aggregated temperature value (C), None if there is no usable data (the controller
                             then holds the fan level)
        """
        try:
            series = self._read_series()
            error = None
        except (OSError, ValueError, http.client.HTTPException) as e:
            series = []
            error = e
        if not series:
            return self._no_data(error)
        if self._no_data_polls:
            self.log.msg(Log.LOG_INFO, f"{self.name}: usable temperature data are available again")
            self._no_data_polls = 0
            self._state = ""

        temps = [value for _, value in series]
        self.series_labels = self._series_labels(series)
        self.last_per_device_temps = temps
        self.count = len(temps)
        self._temp_read_errors = [0] * self.count
        self._temp_read_errors_total = [0] * self.count
        if self.config.temp_calc == Config.CALC_MIN:
            result = min(temps)
        elif self.config.temp_calc == Config.CALC_MAX:
            result = max(temps)
        else:
            result = sum(temps) / len(temps)
        if self.log.log_level >= Log.LOG_DEBUG:
            self.log.msg(Log.LOG_DEBUG, f"{self.name}: {len(temps)} series, temps={[f'{t:.1f}' for t in temps]} "
                         f"result={result:.1f}C")
        return result


# End.
