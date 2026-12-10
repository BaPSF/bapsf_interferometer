# Acquisition

[interf_main.py](../interf_main.py) and [interf_raw.py](../interf_raw.py): read both scopes over Ethernet, name and time each shot, and hand it to the outputs. Overview in the [README](../README.md).

Acquisition stops once it has the raw samples. It writes nothing to disk but its log, the shot counter and, with `INTERF_RAW_OUTPUT`, raw output, and computes no phase in the loop. Both scope drivers come from [`lab-scopes`](https://github.com/hjia94/lab_scopes) `v0.5.1`, which reads the LeCroy trigger time as America/Los_Angeles (on Windows, `pip install .` also installs `tzdata`).

## Scopes

| Scope | Ports | Channels | Link |
|---|---|---|---|
| LeCroy (trigger master) | 20 (288 GHz), 29 (282 GHz) | C1/C2 = port 20 ref/plasma, C3/C4 = port 29 ref/plasma | VICP over TCP |
| Rigol DHO804 | 40 (288 GHz) | C1 = ref, C2 = plasma | SCPI, TCP port 5555; uint8 BYTE reads of a -8..92 ms window |

The LeCroy trigger-out is hard-wired to the Rigol trigger input; software assumes this wiring and does not verify it. The two scopes run in lockstep, one cycle per shot:
- The Rigol is armed (`:SINGle`, confirmed out of STOP) right before every LeCroy arm, and nothing else arms it. The LeCroy is armed SINGLE and emits one trigger-out per arm, so the Rigol capture pairs with that LeCroy capture exactly, with no timestamp matching. A free-running LeCroy (NORM/AUTO) is switched to SINGLE, and at start-up both are armed afresh.
- The Rigol has its own thread and one connection kept open across shots. When the LeCroy capture is seen, that thread waits for the Rigol's STOP and reads its capture while the main thread reads the LeCroy channels. The main thread waits for the Rigol result at most `RIGOL_RESULT_WAIT_S` after the capture, then re-arms both, on the same LeCroy connection, before the shot goes to the outputs.
- A capture is read at most once, and a missed shot is skipped, never back-filled.

The numbered rules are in the [interf_raw.py](../interf_raw.py) docstring.

## Running

```bash
LECROY_IP=<address> python interf_main.py
```

- Each LeCroy capture produces a shot line and then a timing line, written to stdout and to `$INTERF_LOG_DIR/interf_acquire.log`. The default directory is `~/data/log`, and the log rotates at midnight, keeping 30 days. A shot line gives:
  - the shot ID, `shot <YYYYMMDD>-<number>`;
  - host time, in Los Angeles time like every time on the line;
  - LeCroy trigger time, and Δt since the previous capture (≈ 3 s steady, ≈ 6 s when a shot is skipped, "-" after a shot with no trigger time);
  - points per channel;
  - time from capture detection to the re-arm of both scopes;
  - any missing scope, with the reason;
  - last, `png <run>-<shot> lag <s>`: PNG's run and shot numbers copied at capture detection, and `host_time` minus the time PNG wrote that shot number; `png -` without PNG or before its first shot number. A lag near 0–0.2 s means the same shot, and about 3 s means PNG's previous shot (D16).
- The timing line, always INFO, is `timing <YYYYMMDD>-<number> (ms) | <step> <ms> | ...`: the steps of the loop pass that captured the shot, in the order they run, each in ms with one decimal (`time.perf_counter()`), and `-` for a step that did not run. Grep `interf_main: timing` for them. The shot counter resumes from shot lines only, and the timings are not sent over the link.
  - `open`: connecting to the LeCroy;
  - `prepare`: reading its trigger mode and arming both scopes if needed, then `armed`, or `not armed` when the LeCroy was still waiting on our own arm or a capture was pending;
  - `wait`: from the end of `prepare` to capture detection;
  - `onoff`: asking the LeCroy whether each `LECROY_CHANNELS` entry is displayed (`<ch>:TRACE?`), once per shot. A channel that is off is not read, and is missing as `trace off`. If a query fails, times out or gets a reply other than ON/OFF, no channel is read, the first channel's reason says why (`on/off check failed: ...`), and the LeCroy is not re-armed;
  - `C1` … `C4` (`LECROY_CHANNELS`): each channel's read on its own, which includes the scope's processing and the network transfer; `-` for a channel that is off, failed or was not read;
  - `rigol <read ms> read|missing|not armed|disabled wait <ms> polls <n> arm <ms>`: the Rigol channel reads, on its thread beside the LeCroy reads (`-` when not read); then `read`, `missing` (armed but no data; `missing["rigol"]` says why), `not armed` (the LeCroy was armed without it) or `disabled` (`RIGOL_IP` empty); `wait`, the main thread's wait for the Rigol result after the LeCroy reads; `polls`, the status polls for this capture (1: STOP at the first poll); `arm`, the Rigol arm within the last arm of both (`prepare` or `rearm`). `wait`, `polls` and `arm` appear only when that step ran;
  - `rearm`: re-arming both scopes, the Rigol then the LeCroy; `-` when they were not re-armed (a stop request or a LeCroy link error);
  - `crit`: the shot line's `path` (capture detection to re-arm), in ms;
  - `close`: closing the LeCroy connection, after the re-arm;
  - `identify`: assigning the shot identity; `outputs`: every output's `write()` (an `IocLink` only queues the shot);
  - `cycle`: from the previous capture detection to this one.
- Shot identity ([interf_shot.py](../interf_shot.py)): the shot time is the LeCroy trigger time from the WAVEDESC (keep the scope clock NTP-synced), or the host time when a shot has none. A shot is its Los Angeles date plus a number from 0 each day; a background thread saves the counter after every shot, so a restart the same day continues. A gap in the numbers is a lost shot. A host time before the trigger time, or more than `INTERF_TRIG_LAG_MAX_S` after it, is logged as a clock problem.
- A pause in triggers, or a LeCroy that keeps failing to connect or respond, is logged when it starts, then every 5 min, then once more when capture resumes. After a LeCroy error the next attempt waits `LECROY_RETRY_INTERVAL`.
- **Ctrl-C** (or SIGTERM from systemd): a shot already being read is finished and logged. The LeCroy is then set to NORM, and the Rigol thread restores the Rigol's full read range and sends `:RUN` on its own connection, waited for at most 5 s (never a new connection: a Rigol that is down, or disabled, is left as it is). Every connection is closed. A **second** Ctrl-C exits immediately, without restoring the trigger modes.

## Configuration

Each variable is read from the environment at startup; unset means the default. The first eleven rows are in [interf_main.py](../interf_main.py) (the `INTERF_RAW_OUTPUT_*` ones through `streamer.arguments.settings_from_env`), `INTERF_TRIG_LAG_MAX_S` in [interf_shot.py](../interf_shot.py), `INTERF_DATA_DIR` in [interf_store.py](../interf_store.py) (not acquisition), the rest in [interf_raw.py](../interf_raw.py). The time zone of trigger times and shot dates is always America/Los_Angeles, not a setting.

| Variable | Default | Meaning |
|---|---|---|
| `INTERF_LOG_DIR` | `~/data/log` | Log directory |
| `INTERF_IOC_LINK` | unset | `unix:/path` or `tcp:host:port` of a `diag_ioc` listener. When set, every shot is also sent there for live analysis; unset, acquisition runs exactly as before |
| `INTERF_PNG_RUN_PV`, `INTERF_PNG_SHOT_PV` | unset | PNG's CA PVs, e.g. `PNG:RunNumber` and `PNG:ShotNumber`. With both set, acquisition monitors them with pyepics (the `clients` extra) and copies their latest values and timestamps into every shot (`RawShot.png`, the shot line, raw output's `png_*` scalars; D16). At start it waits at most 5 s for both first values, then goes on. If PNG's IOC is down, acquisition runs normally and shots keep the last values. If PNG's IOC is on another subnet, set `EPICS_CA_ADDR_LIST` to its address too. One of the two alone is logged and ignored |
| `INTERF_RAW_OUTPUT` | unset | Raw output's destination (ADIOS, streamer's `RawOutput`, as `interf_sim --raw-output`; [streamer/README.md](../streamer/README.md) has the modes). The mode follows the destination, never the key: an existing directory or a path ending in `/` (e.g. `/var/lib/interf-acquire/raw/`) gets local timestamped files; a `.conf` launches a consumer over SSH; any other existing file is a connection file from a consumer started by hand; a path that does not exist is one ADIOS output (`-1`, `-2`, ... are added if it exists by the time it is opened again). The `.conf` and connection-file modes need `INTERF_RAW_OUTPUT_PRIVATE_KEY`; without it the start-up check fails and acquisition runs without raw output. Raw output never holds up acquisition (D17). Each start writes a timing log `raw_output_<YYYYMMDDTHHMMSS>.jsonl` in `INTERF_LOG_DIR`; it records `io.error` on every failed retry, and is not rotated. Unset, no raw output |
| `INTERF_RAW_OUTPUT_PRIVATE_KEY` | unset | Curve25519 private key, for a `.conf` or connection-file destination; ignored for local files |
| `INTERF_RAW_OUTPUT_COMPRESSION` | unset | Compression configuration for socket output, e.g. `streamer/conf/blosc2-zstd.conf` |
| `INTERF_RAW_OUTPUT_BUFFER_S` | 60 s | Queue length in time (shots at 3 s each, about 9.3 MB a shot); a full queue drops a queued shot from raw output, and the count is logged at stop |
| `INTERF_RAW_OUTPUT_FILE_S` | 3600 s | A directory destination starts a new file this often |
| `INTERF_RAW_OUTPUT_RETRY_S` | 3 s | Wait after a raw output error before opening a new output and retrying the same shot |
| `INTERF_RAW_OUTPUT_SOCKET_TIMEOUT_S` | 30 s | Socket connect and per-shot acknowledgement, for a connection file (a `.conf` sets its own) |
| `INTERF_SHOT_STATE` | `~/data/state/shot_counter.json` | Shot counter state (date and last number). Keep it on a local disk and outside `INTERF_LOG_DIR`, whose rotated files are deleted. At start, counting resumes after the later of this file and the last shot line in `interf_acquire.log` and its newest rotated copy. An unreadable file is logged as a warning; only if the logs hold no shot either can a running day repeat numbers |
| `INTERF_TRIG_LAG_MAX_S` | 5 s | Largest normal host time − trigger time; outside 0 to this, a clock problem is logged. 0 disables the check |
| `INTERF_DATA_DIR` | `~/data/interferometer` | `interf_store`'s directory of the daily HDF5 files, created if missing; `interf-store.service` sets `/var/lib/interferometer/hdf5`. `--data-dir` overrides it |
| `LECROY_IP` | a dummy placeholder | **Set it** to the LeCroy's address, in the host's `acquire.env` |
| `LECROY_CHANNELS` | `C1,C2,C3,C4` | Channels read, comma-separated. The first one carries the sweep counter used to detect a fresh capture. Each must be one of `C1` … `C<LECROY_N_CHANNELS>`; otherwise acquisition stops at startup with an error naming the bad entries, since a channel the scope lacks would cost a `LECROY_TIMEOUT` at every connection and every shot |
| `LECROY_TIMEOUT` | 5 s | VICP socket timeout |
| `LECROY_N_CHANNELS` | 4 | Input channels on the LeCroy: 2, 4 or 8 (anything else stops acquisition at startup). Passed to the driver so it skips its channel-count probe, which costs a full `LECROY_TIMEOUT` per connection on the HDO4104 |
| `LECROY_RETRY_INTERVAL` | 5 s | Wait before retrying after a LeCroy error |
| `TRIGGER_TIMEOUT` | 10 s | How long to wait for a trigger before logging a pause and retrying |
| `RIGOL_IP`, `RIGOL_REF_CH`, `RIGOL_PLA_CH` | empty, `C1`, `C2` | Rigol address and channels; the lab's address is set in the host's `acquire.env`, never in this repository. `RIGOL_IP=` (empty) disables the Rigol: it is never contacted, and every shot has `missing["rigol"]` = `disabled (RIGOL_IP empty)`, so P40 is published as missing with that reason |
| `RIGOL_WINDOW_S` | `-0.008,0.092` | Read window in s relative to the trigger, start included, stop excluded. Bench 2026-12-04: 625,000 points of the 1M record at 6.25 MSa/s, read as uint8 BYTE codes in about 0.33–0.39 s for both channels |
| `RIGOL_SETTLE_S` | 0.1 s | Wait after STOP before reading (bench: reading at once failed about 1 in 10) |
| `RIGOL_POLL_S` | 0.05 s | Between `:TRIGger:STATus?` polls |
| `RIGOL_IO_TIMEOUT_S` | 1 s | Limit for each per-shot reply |
| `RIGOL_ARM_TIMEOUT_S` | 1 s | For the status to leave STOP after `:SINGle` |
| `RIGOL_CONNECT_TIMEOUT` | 1 s | TCP connect timeout |
| `RIGOL_STOP_WAIT_S` | 0.5 s | After the LeCroy capture is seen, for the Rigol to show STOP. Its record ends about 0.12 s after the trigger, so it has normally stopped before the first poll. Running out is "no Rigol trigger": the connection stays open |
| `RIGOL_RESULT_WAIT_S` | 1.5 s | After the LeCroy capture is seen, how long the main thread waits for the Rigol result: stop wait + settle + read (bench max 0.39 s, plus about 0.25 s of window setup on the first shot after a connect). Set from the Rigol's own times, not the shot rate |
| `RIGOL_RETRY_DELAYS_S` | `3,3,3,60,300,600` | s from a Rigol failure to each reconnect; the last repeats (J, 2026-12-08) |

A Rigol failure (a lost shot: a bad or missing reply, an arm not confirmed, a capture no longer STOP after the settle; a settings error; a failed connect) closes the connection, and reconnects follow `RIGOL_RETRY_DELAYS_S`: three retries 3 s apart, then 1, 5 and 10 min, then every 10 min. A reconnect counts as failed if it cannot connect or its next shot is lost; only a good shot starts the schedule over. Meanwhile shots go out without the Rigol, with the reason and the time to the next retry in `missing["rigol"]`. "No Rigol trigger" (armed, but no STOP within `RIGOL_STOP_WAIT_S`) and a result later than `RIGOL_RESULT_WAIT_S` are not failures: the connection stays open, and the next arm sends `:SINGle` again. Every Rigol wait is bounded by these settings, so a silent Rigol holds the LeCroy at most `RIGOL_RESULT_WAIT_S` after a capture, and at most `RIGOL_ARM_TIMEOUT_S` + 2 × `RIGOL_IO_TIMEOUT_S` at an arm.

## Output

`interf_raw.acquire_shot(state, stop_requested)` returns `None` when nothing was captured (a pause, a LeCroy error, or a stop request), or a `RawShot` with these fields:

- `lecroy`: `{ch: (int16 samples, 346-byte WAVEDESC)}`;
- `rigol`: `{ch: (uint8 BYTE codes over RIGOL_WINDOW_S, calibration metadata dict)}`. The Rigol has no header block, so voltages are `(code - y_origin - y_reference) * y_increment`;
- `missing`: `{"lecroy" | "rigol": reason}`. A missing Rigol has an empty data dict. `missing["lecroy"]` lists failed channels, and `lecroy` still holds the channels that were read;
- `host_time` and `critical_path_s`;
- `png`: PNG's `{"run", "run_time", "shot", "shot_time"}` copied right after `host_time`, None per value not yet received, or `None` without PNG (D16). A value can be unchanged from earlier shots; a reader matches it to this shot when `abs(host_time - shot_time) < 0.3 s`;
- `shot_date`, `shot_number`, `shot_time` and `time_source` (`trigger` or `host`): `None` from `acquire_shot`, then set by `interf_main` before the outputs. Raw output does not store them.

`interf_main.main(outputs)` assigns each shot's identity, writes the shot to every output, then logs it. A failing output is logged (traceback when it starts failing, a count every 5 min, a line on recovery) and never stops the other outputs or the loop. The command-line entry point passes an `IocLink` when `INTERF_IOC_LINK` is set and a `RawOutput` when `INTERF_RAW_OUTPUT` is set, in that order. A `RawOutput` that fails its start-up checks is logged, and acquisition runs without raw output. Its `write()` only queues the shot (the `outputs` timing step stays under 1 ms); a writer thread converts and writes it, and on any error opens a new output and retries the same shot (D17). After each shot, acquisition reads the writer's status (`RawOutput.error`, no lock and no I/O) and logs a raw output outage as `raw output failed (...)` when it starts, every 5 min while it lasts, and `raw output recovered` once a shot is written again; each failed retry is only in the timing log. On exit, the link closes first, then raw output gets at most 15 s to write what is queued, and `raw output closed: written <n>, dropped <n>, unsent <n>` is logged (a warning when any shot was dropped or left unsent).

With `INTERF_IOC_LINK`, the output is an `IocLink` ([diag_ioc/link.py](../diag_ioc/link.py)). Its `write()` only queues the shot; a background thread encodes it with [interf_payload.py](../interf_payload.py) (schema 2: the shot identity, then the raw arrays) and sends it. It is latest-wins: it keeps at most the 2 newest unsent shots, never blocks acquisition, and does not resend a shot lost during an outage (completeness is raw output's job, D9). An outage is logged when it starts, every 5 min, and on recovery with the number of shots not delivered; reconnection is retried every 5 s. Each delivered shot logs, from the sender thread, `IOC link <address> timing (ms) | encode <ms> | send <ms> | sent <count>`; a reconnect before the send is not counted in it.
