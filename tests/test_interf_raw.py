"""interf_raw without scopes: the lockstep cycle (rules 1-4), the Rigol thread and its retry schedule, RIGOL_IP empty
disabling the Rigol, the per-shot on/off check, the channel settings."""
import logging
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np
from lab_scopes.errors import ScopeConnectionError, ScopeTimeoutError
from lab_scopes.rigol import RigolNoTrigger, RigolShot, RigolShotLost

import interf_raw
from interf_raw import AcqState, RigolWorker, StepTimes
from ioc_harness import REPO


class DisabledRigolTests(unittest.TestCase):
	def test_an_empty_rigol_ip_never_contacts_the_rigol(self):
		state, missing, times = AcqState(), {}, StepTimes()
		with mock.patch.object(interf_raw, "RIGOL_IP", ""), \
				mock.patch.object(interf_raw, "RigolDHO800", side_effect=AssertionError("Rigol contacted")) as rigol, \
				mock.patch.object(interf_raw, "RigolWorker", side_effect=AssertionError("Rigol thread started")), \
				mock.patch.object(interf_raw, "_lecroy_open", side_effect=OSError("no LeCroy")):
			cycle, note = interf_raw._arm_rigol(state)
			self.assertEqual(interf_raw._collect_rigol(state, None, note, time.monotonic(), missing, times), {})
			with self.assertLogs("interf_raw", logging.ERROR) as logs:
				interf_raw.acquire_shot(state, lambda: True)  # no LeCroy; no Rigol thread either
				interf_raw.release_scopes(state)
		rigol.assert_not_called()
		self.assertIsNone(cycle)
		self.assertEqual(missing, {"rigol": "disabled (RIGOL_IP empty)"})  # P40's missing reason in SHOT:MISSING
		self.assertEqual((times.rigol, times.rigol_arm_s), ("disabled", None))
		self.assertEqual(len(logs.records), 1, logs.output)  # the LeCroy's NORM only


class _Scope:
	"""The LeCroyScope surface _prepare and _consume use. `trace` is {ch: :TRACE? reply, or an exception it raises},
	others ON; "TRIG_MODE?" answers `mode`. `events`, if given, records reads and arms in order."""

	def __init__(self, mode="STOP", events=None, **trace):
		self.trace, self.mode = trace, mode
		self.scope = self  # LeCroyScope.scope: the transport _lecroy_displayed queries
		self.acquired = []
		self.armed = 0
		self.events = [] if events is None else events

	def query(self, cmd):
		if cmd == "TRIG_MODE?":
			return self.mode
		reply = self.trace.get(cmd.removesuffix(":TRACE?"), "ON")
		if isinstance(reply, Exception):
			raise reply
		return reply

	def acquire(self, ch, raw=False):
		self.acquired.append(ch)
		self.events.append(f"lecroy read {ch}")
		return (ch, b"wavedesc")

	def sweeps_per_acq(self, channel):
		return 0

	def arm_master_single(self, channel=None):
		self.armed += 1
		self.events.append("lecroy arm")


def _rigol_shot(polls=1):
	waves = {ch: mock.Mock(raw=np.arange(5, dtype=np.uint8), metadata={"x_increment": 1.6e-7, "channel": ch})
	         for ch in ("C1", "C2")}
	return RigolShot(stop_time=time.time(), stop_monotonic=time.monotonic(), read_s=0.33, waves=waves, polls=polls)


class _StubWorker:
	"""RigolWorker's main-thread surface, recording calls in `events`."""

	def __init__(self, events, arm_reply=(7, None), result_reply=None):
		self.events, self.arm_reply = events, arm_reply
		self.result_reply = (_rigol_shot(), None) if result_reply is None else result_reply
		self.requested = []

	def arm(self):
		self.events.append("rigol arm")
		return self.arm_reply

	def capture(self, cycle):
		self.events.append("rigol capture")
		self.requested.append(cycle)
		return 100 + cycle

	def result(self, number, until):
		self.events.append("rigol result")
		return self.result_reply


class LockstepTests(unittest.TestCase):
	"""Rules 1-4 in interf_raw's cycle, with a stub Rigol thread."""

	def _consume(self, scope, state, stop=False):
		with mock.patch.object(interf_raw, "LECROY_CHANNELS", ("C1", "C2")), mock.patch.object(interf_raw, "RIGOL_IP", "rigol"):
			times = StepTimes()
			shot = interf_raw._consume(scope, state, lambda: stop, times)
		return shot, times

	def test_rigol_reads_beside_the_lecroy_then_both_rearm_rigol_first(self):
		events = []
		worker = _StubWorker(events)
		state = AcqState(lecroy_armed=True, rigol_cycle=3, rigol=worker)
		shot, times = self._consume(_Scope(events=events), state)
		# Rule 4: the capture request goes before the LeCroy reads; rule 1: the Rigol arm right before the LeCroy arm.
		self.assertEqual(events, ["rigol capture", "lecroy read C1", "lecroy read C2", "rigol result", "rigol arm",
		                          "lecroy arm"])
		self.assertEqual(worker.requested, [3])
		self.assertEqual(sorted(shot.rigol), ["C1", "C2"])
		self.assertEqual(shot.rigol["C1"][0].dtype, np.uint8)
		self.assertNotIn("rigol", shot.missing)
		self.assertEqual((state.rigol_cycle, state.rigol_note, state.lecroy_armed), (7, None, True))
		self.assertEqual((times.rigol, times.rigol_s, times.rigol_polls), ("read", 0.33, 1))
		self.assertIsNotNone(times.rigol_wait_s)
		self.assertIsNotNone(times.rigol_arm_s)

	def test_a_lecroy_arm_without_the_rigol_gives_its_shot_the_reason(self):
		events = []
		worker = _StubWorker(events, arm_reply=(None, "connect failed: boom; next retry in 3 s"))
		state = AcqState(lecroy_armed=True, rigol_cycle=3, rigol=worker)
		self._consume(_Scope(events=events), state)
		self.assertEqual(state.rigol_cycle, None)
		events.clear()
		shot, times = self._consume(_Scope(events=events), state)
		self.assertNotIn("rigol capture", events)  # never asked for a capture it was not armed for
		self.assertEqual(shot.missing["rigol"], "not armed for this shot: connect failed: boom; next retry in 3 s")
		self.assertEqual((shot.rigol, times.rigol), ({}, "not armed"))

	def test_a_missing_rigol_result_does_not_hold_the_lecroy(self):
		events = []
		worker = _StubWorker(events, result_reply=(None, "RigolShotLost: C2: no reply; next retry in 3 s"))
		state = AcqState(lecroy_armed=True, rigol_cycle=3, rigol=worker)
		shot, times = self._consume(_Scope(events=events), state)
		self.assertEqual(shot.missing["rigol"], "RigolShotLost: C2: no reply; next retry in 3 s")
		self.assertEqual(times.rigol, "missing")
		self.assertEqual(events[-2:], ["rigol arm", "lecroy arm"])

	def test_a_stop_request_arms_neither(self):
		events = []
		state = AcqState(lecroy_armed=True, rigol_cycle=3, rigol=_StubWorker(events))
		shot, times = self._consume(_Scope(events=events), state, stop=True)
		self.assertNotIn("rigol arm", events)
		self.assertNotIn("lecroy arm", events)
		self.assertEqual((state.rigol_cycle, state.lecroy_armed, times.rearm_s), (None, False, None))
		self.assertIn("C1", shot.rigol)  # the shot itself is still read

	def test_start_up_arms_both_even_when_the_lecroy_is_already_single(self):
		for armed_by_us, expect in ((False, ["rigol arm", "lecroy arm"]), (True, [])):
			with self.subTest(armed_by_us=armed_by_us):
				events = []
				state = AcqState(lecroy_armed=armed_by_us, rigol=_StubWorker(events))
				with mock.patch.object(interf_raw, "RIGOL_IP", "rigol"):
					armed = interf_raw._prepare(_Scope(mode="SINGLE", events=events), state, StepTimes())
				self.assertEqual(events, expect)
				self.assertEqual(armed, not armed_by_us)


class _FakeRigol:
	"""RigolDHO800's shot-cycle surface. Class-level scripts, reset by RigolWorkerTests.setUp:
	`connects`: per construction, an exception to raise or None; `steps`: {"arm"|"wait"|"read": [exception, or a
	callable run instead]}; empty means success."""
	connects, steps, instances, connect_times = [], {}, [], []

	def __init__(self, ip, port=5555, timeout=5.0, verbose=True):
		_FakeRigol.connect_times.append(time.monotonic())
		if _FakeRigol.connects and (error := _FakeRigol.connects.pop(0)) is not None:
			raise error
		self.idn = "RIGOL TECHNOLOGIES,DHO804,FAKE,00.01.05"
		self.calls = []
		self.connected = True
		_FakeRigol.instances.append(self)

	def _step(self, name, default):
		script = _FakeRigol.steps.get(name)
		if script:
			action = script.pop(0)
			if isinstance(action, BaseException):
				if not isinstance(action, RigolNoTrigger):
					self.connected = False  # lab_scopes closes on every error but RigolNoTrigger
				raise action
			return action()
		return default()

	def start_shots(self, channels, **settings):
		self.calls.append(("start_shots", tuple(channels), settings))

	def arm(self, confirm=False):
		self.calls.append(("arm", confirm))
		self._step("arm", lambda: None)

	def wait_capture(self, timeout=None):
		self.calls.append(("wait_capture", timeout))
		return self._step("wait", lambda: (time.time(), time.monotonic()))

	def read_capture(self):
		self.calls.append(("read_capture",))
		return self._step("read", _rigol_shot)

	def leave_running(self):
		self.calls.append(("leave_running",))

	def close(self):
		self.calls.append(("close",))
		self.connected = False


class RigolWorkerTests(unittest.TestCase):
	"""The Rigol thread against a fake driver: lockstep requests, failures, J's retry schedule (2026-12-08)."""

	DELAYS = (0.05, 0.05, 0.05, 0.1, 0.15, 0.2)  # the schedule's shape, scaled down

	def setUp(self):
		_FakeRigol.connects, _FakeRigol.steps, _FakeRigol.instances, _FakeRigol.connect_times = [], {}, [], []
		patch = mock.patch.object(interf_raw, "RigolDHO800", _FakeRigol)
		patch.start()
		self.addCleanup(patch.stop)
		self.workers = []
		self.addCleanup(lambda: [w.close(2.0) for w in self.workers])

	def _worker(self):
		worker = RigolWorker("rigol", ("C1", "C2"), retry_delays=self.DELAYS)
		self.workers.append(worker)
		worker.wait_settled(2.0)
		return worker

	def _shot(self, worker):
		cycle, why = worker.arm()
		self.assertIsNotNone(cycle, why)
		return worker.result(worker.capture(cycle), time.monotonic() + 2.0)

	def _until(self, condition, timeout=2.0):
		end = time.monotonic() + timeout
		while not condition():
			self.assertLess(time.monotonic(), end, "condition not reached")
			time.sleep(0.005)

	def test_the_default_schedule_is_three_retries_then_1_5_10_min_then_every_10_min(self):
		self.assertEqual(interf_raw.RIGOL_RETRY_DELAYS_S, (3, 3, 3, 60, 300, 600))
		self.assertEqual([interf_raw._retry_delay(n) for n in range(1, 10)], [3, 3, 3, 60, 300, 600, 600, 600, 600])

	def test_one_lockstep_shot_on_a_kept_open_connection(self):
		worker = self._worker()
		for _ in range(3):
			shot, why = self._shot(worker)
			self.assertIsNone(why)
			self.assertEqual(sorted(shot.waves), ["C1", "C2"])
		self.assertEqual(len(_FakeRigol.instances), 1)
		calls = _FakeRigol.instances[0].calls
		self.assertEqual(calls[0][:2], ("start_shots", ("C1", "C2")))
		self.assertEqual(calls[0][2]["window"], (-0.008, 0.092))
		self.assertIs(calls[0][2]["arm"], False)  # armed only by arm(), right before the LeCroy (rule 1)
		self.assertEqual(calls[1:4], [("arm", True), ("wait_capture", interf_raw.RIGOL_STOP_WAIT_S), ("read_capture",)])

	def test_a_lost_shot_closes_and_the_next_arm_is_skipped_at_once_until_the_retry(self):
		_FakeRigol.steps = {"read": [RigolShotLost("C2: :WAVeform:DATA? (window 625000 points): no reply")]}
		worker = self._worker()
		shot, why = self._shot(worker)
		self.assertIsNone(shot)
		self.assertTrue(why.startswith("RigolShotLost: C2: :WAVeform:DATA?"), why)
		self.assertIn("; next retry in 0 s", why)
		t = time.monotonic()
		cycle, why = worker.arm()
		self.assertLess(time.monotonic() - t, 0.02)  # no waiting while it is down (or reconnecting)
		self.assertIsNone(cycle)
		self._until(lambda: len(_FakeRigol.instances) == 2 and worker.unavailable() is None)
		self.assertGreaterEqual(_FakeRigol.connect_times[1] - _FakeRigol.connect_times[0], self.DELAYS[0])
		self.assertEqual(worker._failures, 1)  # a reconnect alone is not a good shot
		shot, why = self._shot(worker)
		self.assertIsNone(why)
		self.assertEqual(worker._failures, 0)

	def test_failed_reconnects_follow_the_schedule(self):
		_FakeRigol.connects = [ScopeConnectionError("cannot connect")] * 7
		worker = self._worker()
		self._until(lambda: len(_FakeRigol.connect_times) == 8, timeout=5.0)
		gaps = np.diff(_FakeRigol.connect_times)
		expected = [interf_raw._retry_delay(n, self.DELAYS) for n in range(1, 8)]
		for gap, delay in zip(gaps, expected):
			self.assertGreaterEqual(gap, delay - 0.005)
			self.assertLess(gap, delay + 0.1)
		self._until(lambda: worker.unavailable() is None)
		self.assertEqual(worker._failures, 7)

	def test_down_reason_names_the_error_and_the_next_retry(self):
		_FakeRigol.connects = [ScopeConnectionError("jammed: power-cycle the Rigol")]
		worker = RigolWorker("rigol", ("C1", "C2"), retry_delays=(600,))
		self.workers.append(worker)
		worker.wait_settled(2.0)
		self._until(lambda: worker._state == "down")
		self.assertEqual(worker.unavailable(),
		                 "connect failed: ScopeConnectionError: jammed: power-cycle the Rigol; next retry in 10 min")

	def test_no_trigger_keeps_the_connection_and_is_no_failure(self):
		_FakeRigol.steps = {"wait": [RigolNoTrigger("no trigger within 0.5 s (scope armed, status WAIT)")]}
		worker = self._worker()
		shot, why = self._shot(worker)
		self.assertEqual(why, "no Rigol trigger within 0.5 s of the LeCroy capture")
		self.assertEqual((worker._failures, worker.unavailable()), (0, None))
		shot, why = self._shot(worker)
		self.assertIsNone(why)
		self.assertEqual(len(_FakeRigol.instances), 1)

	def test_a_late_result_is_dropped_and_not_counted_as_a_failure(self):
		release = threading.Event()
		_FakeRigol.steps = {"read": [lambda: (release.wait(2.0), _rigol_shot())[1]]}
		worker = self._worker()
		cycle, _ = worker.arm()
		with mock.patch.object(interf_raw, "RIGOL_RESULT_WAIT_S", 0.05):
			shot, why = worker.result(worker.capture(cycle), time.monotonic() + 0.05)
		self.assertEqual(why, "no Rigol result within 0.05 s of the LeCroy capture")
		self.assertEqual(worker.arm(), (None, "still reading an earlier shot"))
		release.set()
		self._until(lambda: worker.unavailable() is None)
		with self.assertLogs("interf_raw", logging.INFO) as logs:
			shot, why = self._shot(worker)
		self.assertIsNone(why)
		self.assertTrue(any("late Rigol reply" in line for line in logs.output), logs.output)
		self.assertEqual(worker._failures, 0)

	def test_a_capture_for_another_arm_is_refused(self):
		worker = self._worker()
		cycle, _ = worker.arm()
		self.assertEqual(worker.result(worker.capture(cycle + 99), time.monotonic() + 1.0),
		                 (None, "Rigol not armed for this shot"))

	def test_close_leaves_the_rigol_running_on_its_own_connection_and_never_opens_another(self):
		worker = self._worker()
		self._shot(worker)
		worker.close(2.0)
		self.assertEqual(_FakeRigol.instances[0].calls[-2:], [("leave_running",), ("close",)])
		self.assertEqual(len(_FakeRigol.connect_times), 1)
		_FakeRigol.connects = [ScopeTimeoutError("no reply")]
		down = RigolWorker("rigol", ("C1", "C2"), retry_delays=(600,))
		down.wait_settled(2.0)
		with self.assertLogs("interf_raw", logging.WARNING) as logs:
			down.close(2.0)
		self.assertEqual(len(_FakeRigol.connect_times), 2)  # no new connection to restore a Rigol that is down
		self.assertTrue(any("not set to RUN" in line for line in logs.output), logs.output)
		self.assertFalse(down._thread.is_alive())


class OnOffCheckTests(unittest.TestCase):
	def _consume(self, scope):
		with mock.patch.object(interf_raw, "LECROY_CHANNELS", ("C1", "C2", "C3", "C4")), \
				mock.patch.object(interf_raw, "RIGOL_IP", ""):
			times = StepTimes()  # channels_s is keyed by LECROY_CHANNELS at construction
			shot = interf_raw._consume(scope, AcqState(lecroy_armed=True, rigol_note=interf_raw.RIGOL_DISABLED),
			                           lambda: False, times)
		return shot, times

	def test_an_off_channel_is_not_read_and_the_others_are(self):
		scope = _Scope(C3="OFF")
		shot, times = self._consume(scope)
		self.assertEqual(scope.acquired, ["C1", "C2", "C4"])
		self.assertEqual(sorted(shot.lecroy), ["C1", "C2", "C4"])
		self.assertEqual(shot.missing["lecroy"], "C3 trace off")
		self.assertIsNone(times.channels_s["C3"])
		self.assertIsNotNone(times.onoff_s)
		self.assertEqual(scope.armed, 1)  # an off channel is no link error

	def test_a_timeout_or_unexpected_reply_in_the_check_reads_no_channel_and_skips_the_rearm(self):
		cases = {
			"ScopeTimeoutError: no reply": _Scope(C2=ScopeTimeoutError("no reply")),  # not counted as off
			"ScopeProtocolError: C3:TRACE? replied 'GARBLED', neither ON nor OFF": _Scope(C3="garbled"),
		}
		for reason, scope in cases.items():
			with self.subTest(reason):
				shot, times = self._consume(scope)
				self.assertEqual(scope.acquired, [])
				self.assertEqual(shot.lecroy, {})
				self.assertEqual(shot.missing["lecroy"],
				                 f"C1 on/off check failed: {reason}; C2 not read; C3 not read; C4 not read")
				self.assertEqual(scope.armed, 0)
				self.assertIsNone(times.rearm_s)
				self.assertIsNotNone(times.onoff_s)


class ChannelConfigTests(unittest.TestCase):
	def test_channels_within_the_count_pass(self):
		for channels, n in ((("C1", "C2", "C3", "C4"), 4), (("C1", "C8"), 8), (("C2",), 2)):
			with self.subTest(channels=channels, n=n):
				interf_raw._check_lecroy_channels(channels, n)

	def test_a_channel_beyond_the_count_or_a_bad_count_is_refused(self):
		for channels, n, expected in ((("C1", "C5", "C6"), 4, "'C5', 'C6' not among C1..C4"),
		                              (("C1", "c2"), 4, "'c2' not among C1..C4"),
		                              (("C1",), 3, "LECROY_N_CHANNELS=3 must be one of")):
			with self.subTest(channels=channels, n=n):
				with self.assertRaises(ValueError) as caught:
					interf_raw._check_lecroy_channels(channels, n)
				self.assertIn(expected, str(caught.exception))
				self.assertIn("LECROY_N_CHANNELS", str(caught.exception))

	def test_import_fails_before_any_scope_contact(self):
		env = dict(os.environ, LECROY_CHANNELS="C1,C2,C5", LECROY_N_CHANNELS="4", LECROY_IP="192.0.2.1")  # TEST-NET-1
		done = subprocess.run([sys.executable, "-c", "import interf_raw"], cwd=REPO, env=env, capture_output=True,
		                      text=True, timeout=60)
		self.assertNotEqual(done.returncode, 0)
		self.assertIn("ValueError: LECROY_CHANNELS=C1,C2,C5: 'C5' not among C1..C4 (LECROY_N_CHANNELS=4)", done.stderr)


if __name__ == "__main__":
	unittest.main()
