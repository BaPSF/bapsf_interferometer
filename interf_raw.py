# -*- coding: utf-8 -*-
"""Same-shot raw acquisition from the interferometer scopes, in lockstep.

The LeCroy (ports 20, 29) is the trigger master; its trigger-out is hard-wired to the Rigol
DHO804 (port 40) trigger input; software assumes this wiring and does not verify it. One cycle
per shot; rules cited by number below:
  1. The Rigol is armed (`:SINGle`, confirmed out of STOP) right before every LeCroy arm, and
     nothing else arms it. A SINGLE LeCroy emits one trigger-out per arm, so the Rigol capture
     belongs to that LeCroy arm: no timestamp matching. `AcqState.rigol_cycle` names the Rigol
     arm that went with the current LeCroy arm; None: the LeCroy was armed without the Rigol,
     and the shot says why in missing["rigol"].
  2. A free-running LeCroy (NORM/AUTO) is switched to SINGLE; free-running, it emits a
     trigger-out every shot, breaking rule 1. At start-up both are armed afresh, whatever the
     LeCroy was doing.
  3. A capture is read at most once: `lecroy_armed` and `rigol_cycle` are cleared when a capture
     is consumed and set only by an arm, so a failed re-arm re-arms, never re-reads.
  4. When the LeCroy capture is seen, the Rigol thread is asked for its capture at once and reads
     it while the main thread reads the LeCroy channels. The main thread waits for the Rigol
     result at most RIGOL_RESULT_WAIT_S after the capture was seen, then arms both again
     (rule 1), on the same LeCroy connection, before the shot goes to the outputs.
A missed shot is skipped, never back-filled. Nothing here depends on the shot repetition rate.

The Rigol has its own thread (RigolWorker) and one connection kept open across shots. After a
failure it reconnects on RIGOL_RETRY_DELAYS_S; shots go out meanwhile without the Rigol, with the
reason and the time to the next retry in missing["rigol"]. The LeCroy connection lives within one
`acquire_shot()` call. Scope state is the `AcqState` dataclass owned by the caller.
"""
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field

import numpy as np
from lab_scopes.errors import ScopeConnectionError, ScopeProtocolError, ScopeTimeoutError
from lab_scopes.lecroy import LeCroyScope
from lab_scopes.rigol import RigolDHO800, RigolNoTrigger

log = logging.getLogger(__name__)


def _env(name, default):
	"""Env var `name` converted to type(default) (tuple: comma-separated), else `default`."""
	raw = os.environ.get(name)
	if raw is None:
		return default
	if isinstance(default, tuple):
		return tuple(s.strip() for s in raw.split(","))
	return type(default)(raw)


#===============================================================================================================================================
LECROY_IP = _env("LECROY_IP", "10.10.10.10")  # placeholder until the real address is known
LECROY_CHANNELS = _env("LECROY_CHANNELS", ("C1", "C2", "C3", "C4"))  # [0] carries the sweep counter
LECROY_TIMEOUT = _env("LECROY_TIMEOUT", 5.0)  # s, VICP socket timeout; bounds every LeCroy call
# Given, the driver skips its channel-count probe, which costs a full LECROY_TIMEOUT per open on the HDO4104
# (C5:TRACE? never answers). _check_lecroy_channels bounds LECROY_CHANNELS by it.
LECROY_N_CHANNELS = _env("LECROY_N_CHANNELS", 4)
LECROY_RETRY_INTERVAL = _env("LECROY_RETRY_INTERVAL", 5.0)  # s between attempts while the LeCroy errors
TRIGGER_TIMEOUT = _env("TRIGGER_TIMEOUT", 10.0)  # s; > 3 shot periods, so a timeout means a pause

# "": Rigol disabled, never contacted (missing["rigol"] says so). The address differs per host: the lab's is set in the
# host's acquire.env.
RIGOL_IP = _env("RIGOL_IP", "")
RIGOL_DISABLED = "disabled (RIGOL_IP empty)"
RIGOL_REF_CH = _env("RIGOL_REF_CH", "C1")
RIGOL_PLA_CH = _env("RIGOL_PLA_CH", "C2")
# s relative to the trigger, start included, stop excluded. Bench 2026-12-04: -8..92 ms is 625,000 points of the
# 1M record at 6.25 MSa/s, read as uint8 BYTE codes in ~0.33-0.39 s for both channels.
RIGOL_WINDOW_S = tuple(float(t) for t in _env("RIGOL_WINDOW_S", ("-0.008", "0.092")))
RIGOL_SETTLE_S = _env("RIGOL_SETTLE_S", 0.1)  # s after STOP before reading (bench: reading at once failed ~1 in 10)
RIGOL_POLL_S = _env("RIGOL_POLL_S", 0.05)  # s between :TRIGger:STATus? polls
RIGOL_IO_TIMEOUT_S = _env("RIGOL_IO_TIMEOUT_S", 1.0)  # s, limit for each per-shot reply
RIGOL_ARM_TIMEOUT_S = _env("RIGOL_ARM_TIMEOUT_S", 1.0)  # s for the status to leave STOP after :SINGle
RIGOL_CONNECT_TIMEOUT = _env("RIGOL_CONNECT_TIMEOUT", 1.0)  # s, TCP connect
# s after the LeCroy capture is seen for the Rigol to show STOP. Its record ends ~0.12 s after the trigger, so it has
# normally stopped before the first poll. Running out is "no Rigol trigger": the connection stays open.
RIGOL_STOP_WAIT_S = _env("RIGOL_STOP_WAIT_S", 0.5)
# s after the LeCroy capture is seen that the main thread waits for the Rigol result: stop wait + settle + read (bench
# max 0.39 s, plus ~0.25 s window setup on the first shot after a connect). From the Rigol's own times, not the shot rate.
RIGOL_RESULT_WAIT_S = _env("RIGOL_RESULT_WAIT_S", 1.5)
# s from a failure (the connection is closed then) to each reconnect; the last repeats. J 2026-12-08: three retries,
# then 1 min, 5 min, 10 min, then every 10 min. A reconnect counts as failed if it cannot connect or its next shot
# is lost; only a good shot starts the schedule over.
RIGOL_RETRY_DELAYS_S = tuple(float(t) for t in _env("RIGOL_RETRY_DELAYS_S", ("3", "3", "3", "60", "300", "600")))
RIGOL_STOP_JOIN_S = 5.0  # s release_scopes waits for the Rigol thread (leave_running), within the unit's 30 s stop
_RIGOL_START_WAIT_S = 3.0  # s the first acquire_shot waits for the first Rigol connect, so the first arm has it

_WAIT_SLICE_S = 0.5  # stop-request latency while waiting for a trigger or a retry
_IDLE_LOG_INTERVAL_S = 300.0
# LeCroy errors after which the VICP stream may hold a late or partial reply, so the connection
# is not used again this iteration. Any other error comes after a complete reply.
_LECROY_LINK_ERRORS = (ScopeConnectionError, ScopeTimeoutError, ScopeProtocolError, OSError)


def _check_lecroy_channels(channels, n_channels):
	"""ValueError unless `n_channels` is 2, 4 or 8 and every entry of `channels` is one of C1..C<n_channels>."""
	# Run at import: a channel the scope lacks never answers, so in the loop it would cost a LECROY_TIMEOUT at every
	# open (trace discovery of discover_traces=LECROY_CHANNELS) and every shot (the on/off check).
	if n_channels not in LeCroyScope._VALID_CHANNEL_COUNTS:
		raise ValueError(f"LECROY_N_CHANNELS={n_channels} must be one of {LeCroyScope._VALID_CHANNEL_COUNTS}")
	valid = {f"C{i}" for i in range(1, n_channels + 1)}
	if bad := [ch for ch in channels if ch not in valid]:
		raise ValueError(f"LECROY_CHANNELS={','.join(channels)}: {', '.join(map(repr, bad))} not among C1..C{n_channels}"
		                 f" (LECROY_N_CHANNELS={n_channels})")


_check_lecroy_channels(LECROY_CHANNELS, LECROY_N_CHANNELS)
#===============================================================================================================================================


@dataclass
class AcqState:
	"""Scope state carried between acquire_shot() calls; plain data so a parent process can own it."""
	lecroy_armed: bool = False  # armed by us (or seen SINGLE after that) and its capture not yet consumed
	rigol_cycle: int | None = None  # the Rigol arm that went with the current LeCroy arm (rule 1); None: none
	rigol_note: str | None = None  # why the current LeCroy arm went without the Rigol
	rigol: "RigolWorker | None" = None  # the Rigol thread, started by the first acquire_shot() when RIGOL_IP is set
	idle_kind: str | None = None  # throttled idle logging, see _note_idle
	idle_since: float = 0.0
	idle_logged: float = 0.0
	last_detected: float | None = None  # perf_counter() at the last capture detection, for StepTimes.cycle_s


@dataclass
class StepTimes:
	"""s per step of the acquire_shot() call that captured a shot, by time.perf_counter(); None: the step did not run."""
	open_s: float | None = None
	prepare_s: float | None = None
	prepare_armed: bool = False  # _prepare armed the LeCroy (else it was SINGLE already, or a capture was pending)
	wait_s: float | None = None  # end of _prepare -> capture detected
	onoff_s: float | None = None  # _lecroy_displayed(), before the channel reads; timed even when it raised
	# Every LECROY_CHANNELS entry, in order; None for a channel that failed or was not read.
	channels_s: dict[str, float | None] = field(default_factory=lambda: dict.fromkeys(LECROY_CHANNELS))
	rigol_s: float | None = None  # the Rigol channel reads (RigolShot.read_s, on its thread, beside the LeCroy reads)
	# "read"; "missing" (armed, no data: missing["rigol"] says why); "not armed" (the LeCroy was armed without it);
	# "disabled" (RIGOL_IP empty)
	rigol: str | None = None
	rigol_wait_s: float | None = None  # the main thread's wait for the Rigol result, after the LeCroy reads
	rigol_polls: int | None = None  # Rigol status polls for this capture; 1: STOP already at the first poll
	rigol_arm_s: float | None = None  # the confirmed Rigol arm, within prepare_s or rearm_s (the last arm of both)
	rearm_s: float | None = None  # both scopes; None: not re-armed (stop request or link error); a failed re-arm is timed
	close_s: float | None = None
	cycle_s: float | None = None  # the previous capture detection -> this one; None for the first


@dataclass
class RawShot:
	host_time: float  # time.time() when the LeCroy capture was detected
	lecroy: dict[str, tuple[np.ndarray, bytes]]  # {ch: (int16 samples, 346-byte WAVEDESC)}; channels read
	# {ch: (uint8 BYTE codes over RIGOL_WINDOW_S, calibration metadata)}; {} if missing
	rigol: dict[str, tuple[np.ndarray, dict]]
	missing: dict[str, str]  # {"lecroy" | "rigol": reason}; "lecroy" can coexist with partial lecroy data
	critical_path_s: float  # capture detected -> both re-armed (or not re-armed, on a stop request)
	# Shot identity, assigned by interf_main after the re-arm (interf_shot; docs/ARCHITECTURE.md D14, D15). Not
	# in raw output: streamer.payload ignores these, so the ADIOS output is unchanged.
	shot_date: int | None = None  # YYYYMMDD, America/Los_Angeles
	shot_number: int | None = None  # from 0 each shot_date
	shot_time: float | None = None  # epoch s: the LeCroy trigger time, or host_time when time_source is "host"
	time_source: str | None = None  # "trigger" | "host"
	# Logged by interf_main only: interf_payload and streamer.payload encode named fields, so neither carries it.
	timing: StepTimes = field(default_factory=StepTimes)
	png: dict | None = None  # PngMonitor.latest() at capture detection; None without PNG. Raw output only (D16)


#===============================================================================================================================================
# Rigol

def _duration(seconds):
	"""'12 s' below 90 s, else '5 min'."""
	seconds = max(0.0, seconds)
	return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"


def _retry_delay(failures, delays=None):
	"""s from the `failures`-th failure in a row (1 = the first) to the next reconnect; the last delay repeats."""
	delays = RIGOL_RETRY_DELAYS_S if delays is None else delays
	return delays[min(failures, len(delays)) - 1]


class RigolWorker:
	"""The Rigol on its own thread, with one connection kept open across shots (rules 1 and 4).

	The main thread calls arm(), capture() and result(); the thread does every Rigol I/O, so a slow
	or silent Rigol holds the LeCroy at most RIGOL_RESULT_WAIT_S after a capture and the arm wait
	before an arm. arm() returns at once when the Rigol is not ready: connecting, waiting for a
	retry, or still reading a shot the main thread gave up on.

	Failures: a lost shot (lab_scopes RigolShotLost: a bad or missing reply, never armed, ...), a
	settings error, a failed connect (including the port 5555 jam the constructor detects) all close
	the connection and start the retry schedule (_retry_delay). "No Rigol trigger" is not a failure:
	the connection stays open and the next arm sends :SINGle again. A result the main thread no
	longer waits for is dropped, not counted as a failure.
	"""

	def __init__(self, ip, channels, retry_delays=None):
		self.ip, self.channels = ip, tuple(channels)
		self.retry_delays = RIGOL_RETRY_DELAYS_S if retry_delays is None else tuple(retry_delays)
		self._requests = queue.SimpleQueue()
		self._cv = threading.Condition()
		self._replies = {}  # {request number: (ok, value)}
		self._last_request = 0
		self._state = "connecting"  # "connecting" | "ready" | "busy" | "down" | "stopped"; the thread sets it
		self._failures = 0  # in a row, since the last good shot
		self._retry_at = time.monotonic()
		self._last_error = None
		self._scope = None  # the thread's only
		self._armed = None  # request number of the arm the scope is armed for
		self._thread = threading.Thread(target=self._run, name="rigol", daemon=True)
		self._thread.start()

	# -- main thread ---------------------------------------------------------------------------------------- #

	def unavailable(self):
		"""None when the Rigol can be armed now, else why not (for missing["rigol"])."""
		with self._cv:
			if not self._thread.is_alive():
				return "Rigol thread stopped" if self._state == "stopped" else "Rigol thread died (see log)"
			if self._state == "ready":
				return None
			if self._state == "down":
				return f"{self._last_error}; next retry in {_duration(self._retry_at - time.monotonic())}"
			if self._state == "connecting":
				return "connecting" + (f" (retry after {self._failures} failures)" if self._failures else "")
			return "still reading an earlier shot"

	def wait_settled(self, timeout):
		"""Wait at most `timeout` s while the first connect is in progress."""
		end = time.monotonic() + timeout
		with self._cv:
			while self._state == "connecting" and (left := end - time.monotonic()) > 0:
				self._cv.wait(left)

	def arm(self):
		"""Rule 1: arm for the next LeCroy arm. (cycle, None) once armed (confirmed out of STOP), else (None, why)."""
		why = self.unavailable()
		if why is not None:
			return None, why
		number = self._send("arm")
		limit = RIGOL_ARM_TIMEOUT_S + 2 * RIGOL_IO_TIMEOUT_S
		reply = self._wait(number, limit)
		if reply is None:
			return None, f"arm not done within {limit:g} s"
		ok, value = reply
		return (number, None) if ok else (None, value)

	def capture(self, cycle):
		"""Rule 4: the LeCroy capture of arm `cycle` was just seen; the thread waits for the Rigol's and reads it.
		Returns the request number for result()."""
		return self._send("capture", cycle)

	def result(self, number, until):
		"""(RigolShot, None) for capture request `number`, or (None, why); waits until time.monotonic() `until`."""
		reply = self._wait(number, until - time.monotonic())
		if reply is None:
			return None, f"no Rigol result within {RIGOL_RESULT_WAIT_S:g} s of the LeCroy capture"
		ok, value = reply
		return (value, None) if ok else (None, value)

	def close(self, timeout=RIGOL_STOP_JOIN_S):
		"""Leave the Rigol running (restored read range, :RUN) on the thread's own connection, then end the thread.

		No new connection: a Rigol that is down stays as it is. Waits at most `timeout` s."""
		self._requests.put((0, "stop", None))
		self._thread.join(timeout)
		if self._thread.is_alive():
			log.error("Rigol thread still busy %g s after the stop request; exiting without it", timeout)

	def _send(self, kind, arg=None):
		with self._cv:
			self._last_request += 1
			number = self._last_request
			for old in [n for n in self._replies if n < number]:  # replies nobody waits for any more
				log.info("late Rigol reply to request %d dropped", old)
				del self._replies[old]
		self._requests.put((number, kind, arg))
		return number

	def _wait(self, number, timeout):
		"""The (ok, value) reply to request `number`, or None after `timeout` s or once the thread has ended."""
		end = time.monotonic() + max(0.0, timeout)
		with self._cv:
			while number not in self._replies:
				left = end - time.monotonic()
				if left <= 0 or not self._thread.is_alive():
					return None
				self._cv.wait(left)
			return self._replies.pop(number)

	# -- Rigol thread --------------------------------------------------------------------------------------- #

	def _set_state(self, state):
		with self._cv:
			self._state = state
			self._cv.notify_all()

	def _run(self):
		try:
			while True:
				if self._state in ("connecting", "down") and time.monotonic() >= self._retry_at:
					self._connect()
				wait = max(0.0, self._retry_at - time.monotonic()) if self._state == "down" else None
				try:
					number, kind, arg = self._requests.get(timeout=wait)
				except queue.Empty:
					continue
				if kind == "stop":
					self._leave_running()
					return
				self._handle(number, kind, arg)
		except BaseException:
			log.exception("Rigol thread failed; acquisition continues without the Rigol")
		finally:
			if self._scope is not None:
				self._scope.close()
				self._scope = None
			self._set_state("stopped")

	def _connect(self):
		self._set_state("connecting")
		try:
			scope = RigolDHO800(self.ip, timeout=RIGOL_CONNECT_TIMEOUT, verbose=False)
			try:
				scope.start_shots(self.channels, window=RIGOL_WINDOW_S, settle=RIGOL_SETTLE_S, poll_interval=RIGOL_POLL_S,
				                  io_timeout=RIGOL_IO_TIMEOUT_S, arm_timeout=RIGOL_ARM_TIMEOUT_S, arm=False)
			except BaseException:
				scope.close()
				raise
		except Exception as e:
			self._failed(f"connect failed: {type(e).__name__}: {e}")
			return
		self._scope, self._armed = scope, None
		log.info("Rigol connected: %s%s", scope.idn,
		         f" (retry after {self._failures} failures; its next shot decides)" if self._failures else "")
		self._set_state("ready")

	def _reply(self, number, reply):
		with self._cv:
			if self._state == "busy":
				self._state = "ready"
			self._replies[number] = reply
			self._cv.notify_all()

	def _handle(self, number, kind, arg):
		if self._scope is None:  # sent just as the connection failed
			self._reply(number, (False, self._down_reason()))
			return
		self._set_state("busy")
		try:
			if kind == "arm":
				self._armed = None
				self._scope.arm(confirm=True)
				self._armed = number
				reply = (True, None)
			elif kind == "capture":
				if arg != self._armed:
					reply = (False, "Rigol not armed for this shot")
				else:
					self._armed = None  # one capture per arm (rule 3)
					self._scope.wait_capture(timeout=RIGOL_STOP_WAIT_S)
					shot = self._scope.read_capture()
					if self._failures:
						log.info("Rigol back: good shot after %d failures", self._failures)
					self._failures = 0
					reply = (True, shot)
			else:
				raise ValueError(f"unknown Rigol request {kind!r}")
		except RigolNoTrigger:
			# Armed, but no STOP: the scope missed this trigger (wiring, trigger level). The connection stays open.
			reply = (False, f"no Rigol trigger within {RIGOL_STOP_WAIT_S:g} s of the LeCroy capture")
		except Exception as e:
			why = f"{type(e).__name__}: {e}"
			self._failed(why)
			reply = (False, f"{why}; next retry in {_duration(_retry_delay(self._failures, self.retry_delays))}")
		self._reply(number, reply)

	def _down_reason(self):
		return self._last_error or "Rigol not connected"

	def _failed(self, why):
		"""Close the connection and schedule the next reconnect (J 2026-12-08)."""
		if self._scope is not None:
			self._scope.close()
			self._scope = None
		self._armed = None
		self._failures += 1
		delay = _retry_delay(self._failures, self.retry_delays)
		with self._cv:
			self._last_error = why
			self._retry_at = time.monotonic() + delay
			self._state = "down"
			self._cv.notify_all()
		log.warning("Rigol failure %d in a row: %s; next retry in %s", self._failures, why, _duration(delay))

	def _leave_running(self):
		if self._scope is None:
			log.warning("Rigol not connected at stop: not set to RUN (%s)", self._down_reason())
			return
		try:
			self._scope.leave_running()
			log.info("Rigol left running, read range restored")
		except Exception as e:
			log.error("Rigol not restored at stop: %s: %s", type(e).__name__, e)
		finally:
			if self._scope is not None:
				self._scope.close()
				self._scope = None


def _lecroy_open():
	# One connection per acquire_shot(): a VICP link held open across shots is not safe.
	return LeCroyScope(LECROY_IP, verbose=False, timeout=LECROY_TIMEOUT, discover_traces=LECROY_CHANNELS,
	                   n_channels=LECROY_N_CHANNELS)


def _lecroy_mode(lecroy):
	"""TRIG_MODE? truncated to SIN, STO, NOR, or AUT."""
	return lecroy.scope.query("TRIG_MODE?").strip()[:3].upper()


def _lecroy_displayed(lecroy):
	"""LECROY_CHANNELS entries whose :TRACE? reads ON; a reply neither ON nor OFF raises ScopeProtocolError."""
	# Not LeCroyScope.displayed_channels(): it counts a timed-out reply as off, and a late reply would then answer
	# the next query. Every error propagates here, so it takes the link-error path.
	displayed = []
	for ch in LECROY_CHANNELS:
		reply = lecroy.scope.query(f"{ch}:TRACE?").strip().upper()
		if reply.startswith("ON"):
			displayed.append(ch)
		elif not reply.startswith("OFF"):
			raise ScopeProtocolError(f"{ch}:TRACE? replied {reply!r}, neither ON nor OFF")
	return displayed


def _arm_lecroy(lecroy, state):
	# CLEAR_SWEEPS + SINGLE: exactly one trigger-out, and a zeroed counter so a stale STOP never
	# reads as fresh.
	lecroy.arm_master_single(LECROY_CHANNELS[0])
	state.lecroy_armed = True


def _arm_rigol(state):
	"""(cycle, None) with the Rigol armed, else (None, why): the shot's missing["rigol"]."""
	if not RIGOL_IP:
		return None, RIGOL_DISABLED
	if state.rigol is None:
		return None, "Rigol thread not started"
	cycle, why = state.rigol.arm()
	return cycle, None if cycle is not None else f"not armed for this shot: {why}"


def _arm_both(lecroy, state, times):
	"""Rule 1: the Rigol, then the LeCroy; nothing else arms either."""
	t = time.perf_counter()
	state.rigol_cycle, state.rigol_note = _arm_rigol(state)
	if RIGOL_IP:
		times.rigol_arm_s = time.perf_counter() - t
	_arm_lecroy(lecroy, state)


def _prepare(lecroy, state, times):
	"""Get both scopes listening without disturbing a pending capture; True if it armed them."""
	mode = _lecroy_mode(lecroy)
	if mode == "SIN" and state.lecroy_armed:
		# Waiting for the next shot after our own arm: re-arming would only clear the sweep counter for nothing.
		return False
	if mode == "STO" and state.lecroy_armed and lecroy.sweeps_per_acq(LECROY_CHANNELS[0]) >= 1:
		return False  # an unconsumed capture is waiting (it may have landed after last iteration's wait)
	if mode in ("SIN", "STO", "NOR", "AUT"):
		# SIN not armed by us: start-up (rule 2) or a failed re-arm, so the Rigol may not be armed for it.
		# STO with nothing to consume (rule 3): already consumed, predates us, or stopped by hand.
		# NOR/AUT: rule 2.
		_arm_both(lecroy, state, times)
		return True
	raise RuntimeError(f"unexpected LeCroy TRIG_MODE {mode!r}")


def _arm_and_wait(lecroy, state, stop_requested, times):
	"""True once a fresh capture is present; False on TRIGGER_TIMEOUT or a stop request.

	Raises on LeCroy communication errors.
	"""
	t0 = time.perf_counter()
	times.prepare_armed = _prepare(lecroy, state, times)
	t_prepared = time.perf_counter()
	times.prepare_s = t_prepared - t0
	t_end = time.monotonic() + TRIGGER_TIMEOUT
	while time.monotonic() < t_end:
		if stop_requested():
			return False
		if lecroy.wait_for_stop_then_complete(LECROY_CHANNELS[0], timeout=_WAIT_SLICE_S):
			detected = time.perf_counter()
			times.wait_s = detected - t_prepared
			if state.last_detected is not None:
				times.cycle_s = detected - state.last_detected
			state.last_detected = detected
			return True
	# No state change: the next iteration's _prepare re-classifies the LeCroy.
	_note_idle(state, "no trigger", f"none within {TRIGGER_TIMEOUT:g} s")
	return False


def _collect_rigol(state, request, note, t_seen, missing, times):
	"""Rule 4: this shot's Rigol data, or {} with missing["rigol"] set. `request`: the capture request, None when the
	LeCroy was armed without the Rigol (`note` says why). Waits until RIGOL_RESULT_WAIT_S after `t_seen` (monotonic)."""
	if request is None:
		times.rigol = "disabled" if note == RIGOL_DISABLED else "not armed"
		missing["rigol"] = note or "not armed for this shot"
		return {}
	t = time.perf_counter()
	shot, why = state.rigol.result(request, until=t_seen + RIGOL_RESULT_WAIT_S)
	times.rigol_wait_s = time.perf_counter() - t
	if shot is None:
		times.rigol = "missing"
		missing["rigol"] = why
		return {}
	times.rigol, times.rigol_s, times.rigol_polls = "read", shot.read_s, shot.polls
	return {ch: (wave.raw, wave.metadata) for ch, wave in shot.waves.items()}


def _consume(lecroy, state, stop_requested, times, read_png=None):
	"""Read a detected capture from both scopes in parallel (rule 4), then arm both again (rule 1)."""
	host_time, t0 = time.time(), time.monotonic()
	try:
		png = read_png() if read_png else None  # beside host_time, before scope I/O: a slow transfer must not shift it (D16)
	except Exception:
		png = None  # PngMonitor.latest() never raises; another read_png must not cost the shot
	_note_resumed(state)
	# Consume before reading: an exception anywhere below must never lead to a re-read (rule 3).
	state.lecroy_armed = False
	rigol_cycle, rigol_note, state.rigol_cycle = state.rigol_cycle, state.rigol_note, None
	# Rule 4: the Rigol thread reads its capture while the LeCroy channels are read below.
	rigol_request = state.rigol.capture(rigol_cycle) if rigol_cycle is not None else None

	missing = {}
	lecroy_data = {}
	failed = {}  # {ch: reason}
	link_ok = True
	t = time.perf_counter()
	try:
		displayed = _lecroy_displayed(lecroy)
	except _LECROY_LINK_ERRORS as e:
		# As a link error in the reads below: no channel is read, and no re-arm.
		failed[LECROY_CHANNELS[0]] = f"on/off check failed: {type(e).__name__}: {e}"
		failed.update((rest, "not read") for rest in LECROY_CHANNELS[1:])
		link_ok = False
	times.onoff_s = time.perf_counter() - t
	for i, ch in enumerate(LECROY_CHANNELS if link_ok else ()):
		if ch not in displayed:
			failed[ch] = "trace off"
			continue
		t = time.perf_counter()
		try:
			lecroy_data[ch] = lecroy.acquire(ch, raw=True)
		except _LECROY_LINK_ERRORS as e:
			failed[ch] = f"{type(e).__name__}: {e}"
			failed.update((rest, "not read") for rest in LECROY_CHANNELS[i + 1:])
			link_ok = False
			break
		except Exception as e:
			# One channel without data (e.g. a displayed trace with no capture) must not cost the other port.
			failed[ch] = f"{type(e).__name__}: {e}"
		else:
			times.channels_s[ch] = time.perf_counter() - t
	if failed:
		missing["lecroy"] = "; ".join(f"{ch} {why}" for ch, why in failed.items())
	rigol_data = _collect_rigol(state, rigol_request, rigol_note, t0, missing, times)

	# Rule 1, on this LeCroy connection and before the outputs. Not re-armed on a stop request (release_scopes() sets
	# NORM), nor after a link error (the next iteration reconnects and re-arms both).
	if not stop_requested() and link_ok:
		t = time.perf_counter()
		try:
			_arm_both(lecroy, state, times)
		except Exception as e:
			log.warning("LeCroy re-arm failed (%s); next iteration re-arms both", e)
		times.rearm_s = time.perf_counter() - t
	return RawShot(host_time, lecroy_data, rigol_data, missing, time.monotonic() - t0, png=png)


def _note_idle(state, kind, detail):
	"""Log an idle condition when it starts or changes kind, then every _IDLE_LOG_INTERVAL_S."""
	now = time.monotonic()
	if state.idle_kind is None:
		state.idle_since = now
	elif state.idle_kind == kind and now - state.idle_logged < _IDLE_LOG_INTERVAL_S:
		return
	state.idle_kind, state.idle_logged = kind, now
	log.warning("%s: %s (idle %.0f s)", kind, detail, now - state.idle_since)


def _note_resumed(state):
	if state.idle_kind is not None:
		log.info("capture resumed after %.0f s idle", time.monotonic() - state.idle_since)
		state.idle_kind = None


def _sleep_unless_stopped(seconds, stop_requested):
	t_end = time.monotonic() + seconds
	while not stop_requested() and (left := t_end - time.monotonic()) > 0:
		time.sleep(min(_WAIT_SLICE_S, left))


def _lecroy_failed(state, e, stop_requested):
	_note_idle(state, "LeCroy error", f"{type(e).__name__}: {e}")
	_sleep_unless_stopped(LECROY_RETRY_INTERVAL, stop_requested)


def acquire_shot(state, stop_requested, read_png=None):
	"""One iteration: a RawShot if a LeCroy capture was consumed, else None (pause, LeCroy error, stop).

	`stop_requested()` is polled between waits; once it is true the scopes are left un-re-armed
	and the caller must call release_scopes(state) before exiting. With RIGOL_IP set, the first call
	starts the Rigol thread (state.rigol). `read_png()`, if given, is called once
	per capture for RawShot.png and must not block (interf_png.PngMonitor.latest).
	"""
	if RIGOL_IP and state.rigol is None:
		state.rigol = RigolWorker(RIGOL_IP, (RIGOL_REF_CH, RIGOL_PLA_CH))
		state.rigol.wait_settled(_RIGOL_START_WAIT_S)
	times = StepTimes()
	t = time.perf_counter()
	try:
		lecroy = _lecroy_open()
	except Exception as e:
		_lecroy_failed(state, e, stop_requested)
		return None
	times.open_s = time.perf_counter() - t
	shot = None
	try:
		try:
			captured = _arm_and_wait(lecroy, state, stop_requested, times)
		except Exception as e:
			lecroy.rm_close()  # before the retry sleep
			_lecroy_failed(state, e, stop_requested)
			return None
		# Outside the except above: _consume handles scope errors itself, so anything it raises is
		# a bug for the caller to log with a traceback, not a LeCroy error.
		if captured:
			shot = _consume(lecroy, state, stop_requested, times, read_png)
	finally:
		t = time.perf_counter()
		lecroy.rm_close()
		times.close_s = time.perf_counter() - t
	if shot is not None:
		shot.timing = times
	return shot


def release_scopes(state=None):
	"""Leave both scopes free-running for exit (LeCroy NORM; Rigol read range restored and RUN, on the Rigol
	thread's own connection, never a new one). Ends the Rigol thread. Best effort; failures are logged."""
	try:
		lecroy = _lecroy_open()
		try:
			lecroy.set_trigger_mode("NORM")
		finally:
			lecroy.rm_close()
	except Exception as e:
		log.error("LeCroy not set to NORM: %s", e)
	if state is not None and state.rigol is not None:
		state.rigol.close(RIGOL_STOP_JOIN_S)
		state.rigol, state.rigol_cycle = None, None
