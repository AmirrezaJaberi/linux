#!/usr/bin/env python3
"""Niawell V45 resilient-AT proven-registration native-TX + kernel-edge software UART for Raspberry Pi 3A+ / Zero 2 W.

This helper intentionally bypasses Linux tty/rpi-fw-uart.  It drives GPIO27 (physical pin 13) through a native C realtime TX helper and decodes kernel-timestamped edges from GPIO17 (physical pin 11) for RX.
It supports a configurable fixed modem baud (default 9600) for the SIM800 SMS-only use-case.

Run as root through /usr/local/sbin/niawell-gpio-soft-uart.  The root helper is
kept outside the Qt process so a GPIO fault can never freeze the HMI.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import gc
import json
import mmap
import os
import re
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

TX_GPIO = 27
RX_GPIO = 17
TX_PIN = 13
RX_PIN = 11
DEFAULT_BAUD = 9600
# The requested baud is installed in main() before a GPIO action starts.
SAFE_BAUD = DEFAULT_BAUD
OFFICIAL_BAUDS = (2400, 4800, 9600, 19200, 38400, 57600, 115200, 1200)
LOCK_PATH = "/run/niawell-sim800-gpio.lock"
LOCK_WAIT_SECONDS = 35.0
NATIVE_TX = "/usr/local/sbin/niawell-softuart-tx-native"
BACKEND = "native-tx-kernel-edge-v46-verified-sms-mode"

# BCM283x GPIO register offsets inside /dev/gpiomem.
GPFSEL0 = 0x00
GPSET0 = 0x1C
GPCLR0 = 0x28
GPLEV0 = 0x34

# Linux gpio chardev v1 ABI.  Pi 3/Zero 2 on current Raspberry Pi OS expose
# /dev/gpiochip0; the helper still probes every gpiochip for portability.
GPIOHANDLE_REQUEST_INPUT = 1 << 0
GPIOEVENT_REQUEST_RISING_EDGE = 1 << 0
GPIOEVENT_REQUEST_FALLING_EDGE = 1 << 1
GPIOEVENT_EVENT_RISING_EDGE = 0x01
GPIOEVENT_EVENT_FALLING_EDGE = 0x02
_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_DIRBITS = 2
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_WRITE = 1
_IOC_READ = 2

def _iowr(type_: int, nr: int, size: int) -> int:
    return ((_IOC_READ | _IOC_WRITE) << _IOC_DIRSHIFT) | (type_ << _IOC_TYPESHIFT) | (nr << _IOC_NRSHIFT) | (size << _IOC_SIZESHIFT)

_GPIOEVENT_REQUEST_FMT = "<III32si"
_GPIOEVENT_REQUEST_SIZE = struct.calcsize(_GPIOEVENT_REQUEST_FMT)  # 48
GPIO_GET_LINEEVENT_IOCTL = _iowr(0xB4, 0x04, _GPIOEVENT_REQUEST_SIZE)
_GPIOEVENT_DATA_SIZE = 16  # u64 timestamp + u32 id + u32 padding


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), flush=True)


def _normalize_phone(value: str) -> str:
    s = str(value or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    s = re.sub(r"[\s\-()]+", "", s)
    if s.startswith("0098"):
        s = "+98" + s[4:]
    elif re.fullmatch(r"09\d{9}", s):
        s = "+98" + s[1:]
    digits = s[1:] if s.startswith("+") else s
    return s if digits.isdigit() and 8 <= len(digits) <= 15 else ""


def _ucs2_hex(text: str) -> str:
    return str(text).encode("utf-16-be").hex().upper()


def _needs_ucs2(text: str) -> bool:
    return any(ord(ch) > 0x7E for ch in str(text))


def _compact(text: str) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def _response_text(raw: bytes) -> str:
    return bytes(raw or b"").decode("latin-1", errors="replace").replace("\x00", "")

def _response_ok(raw: bytes) -> bool:
    """Accept both verbose ATV1 OK and numeric ATV0 result-code 0."""
    txt = _response_text(raw)
    if re.search(r"(?i)(^|[\r\n])\s*OK\s*([\r\n]|$)", txt):
        return True
    # ATV0 maps OK to numeric result code 0. Require a complete line so phone
    # numbers/diagnostic bytes cannot be mistaken for success.
    return any(line.strip() == "0" for line in re.split(r"[\r\n]+", txt))

def _response_has_error(raw: bytes) -> bool:
    txt = _response_text(raw).upper()
    if "+CME ERROR:" in txt or "+CMS ERROR:" in txt or "ERROR" in txt:
        return True
    # ATV0 numeric result code 4 means ERROR.
    return any(line.strip() == "4" for line in re.split(r"[\r\n]+", txt))

def _scan_bauds(preferred: int) -> list[int]:
    out = []
    for value in (int(preferred or SAFE_BAUD), SAFE_BAUD, *OFFICIAL_BAUDS):
        if value not in out:
            out.append(value)
    return out


class GpioMem:
    def __init__(self):
        self.fd = None
        self.mm = None
        self.path = ""

    def open(self):
        candidates = ["/dev/gpiomem", "/dev/gpiomem0"]
        last = None
        for p in candidates:
            if not os.path.exists(p):
                continue
            try:
                fd = os.open(p, os.O_RDWR | os.O_SYNC | getattr(os, "O_CLOEXEC", 0))
                mm = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0)
                self.fd, self.mm, self.path = fd, mm, p
                return self
            except Exception as exc:
                last = exc
        raise RuntimeError(f"/dev/gpiomem unavailable: {last or 'device missing'}")

    def close(self):
        if self.mm is not None:
            try: self.mm.close()
            except Exception: pass
            self.mm = None
        if self.fd is not None:
            try: os.close(self.fd)
            except Exception: pass
            self.fd = None

    def _read32(self, off: int) -> int:
        return struct.unpack_from("<I", self.mm, off)[0]

    def _write32(self, off: int, val: int) -> None:
        struct.pack_into("<I", self.mm, off, int(val) & 0xFFFFFFFF)

    def set_input(self, gpio: int) -> None:
        reg = GPFSEL0 + (gpio // 10) * 4
        shift = (gpio % 10) * 3
        v = self._read32(reg)
        v &= ~(0b111 << shift)
        self._write32(reg, v)

    def set_output(self, gpio: int) -> None:
        reg = GPFSEL0 + (gpio // 10) * 4
        shift = (gpio % 10) * 3
        v = self._read32(reg)
        v &= ~(0b111 << shift)
        v |= (0b001 << shift)
        self._write32(reg, v)

    def write(self, gpio: int, level: int) -> None:
        self._write32(GPSET0 if level else GPCLR0, 1 << gpio)

    def read(self, gpio: int) -> int:
        return 1 if (self._read32(GPLEV0) & (1 << gpio)) else 0


class EdgeCapture:
    """Kernel-timestamped GPIO17 transition capture.

    V39 sampled GPIO17 in Python at the middle of every 104us bit.  The user's
    electrical loopback proved the pins/jumper are correct, while the UART test
    returned mostly 0x00.  That is the classic symptom of userspace wake/sampling
    jitter.  V40 therefore never samples data bits on a wall-clock deadline.

    Linux gpio chardev timestamps BOTH rising and falling edges in the kernel.
    We capture those timestamps quickly, then reconstruct 8N1 bytes afterwards.
    Decoder accuracy is therefore tied to the kernel edge timestamps, not to
    Python scheduler latency.
    """
    def __init__(self, gpio: int):
        self.gpio = gpio
        self.chip_fd = None
        self.event_fd = None
        self.chip_path = ""

    def open(self):
        last = None
        for chip in sorted(Path("/dev").glob("gpiochip*")):
            cfd = None
            try:
                cfd = os.open(str(chip), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
                label = b"niawell-soft-uart-rx"[:31].ljust(32, b"\x00")
                buf = bytearray(struct.pack(
                    _GPIOEVENT_REQUEST_FMT,
                    int(self.gpio), GPIOHANDLE_REQUEST_INPUT,
                    GPIOEVENT_REQUEST_RISING_EDGE | GPIOEVENT_REQUEST_FALLING_EDGE,
                    label, 0,
                ))
                fcntl.ioctl(cfd, GPIO_GET_LINEEVENT_IOCTL, buf, True)
                _line, _hflags, _eflags, _label, efd = struct.unpack(_GPIOEVENT_REQUEST_FMT, buf)
                if efd < 0:
                    raise OSError("line event fd not returned")
                os.set_blocking(efd, False)
                self.chip_fd, self.event_fd, self.chip_path = cfd, efd, str(chip)
                return self
            except Exception as exc:
                last = exc
                if cfd is not None:
                    try: os.close(cfd)
                    except Exception: pass
        raise RuntimeError(f"GPIO{self.gpio} edge capture unavailable: {last or 'no gpiochip'}")

    def close(self):
        if self.event_fd is not None:
            try: os.close(self.event_fd)
            except Exception: pass
            self.event_fd = None
        if self.chip_fd is not None:
            try: os.close(self.chip_fd)
            except Exception: pass
            self.chip_fd = None

    @staticmethod
    def _decode_event(raw: bytes):
        if len(raw) < 12:
            return None
        ts, event_id = struct.unpack_from("<QI", raw, 0)
        if event_id not in (GPIOEVENT_EVENT_RISING_EDGE, GPIOEVENT_EVENT_FALLING_EDGE):
            return None
        return int(ts), int(event_id)

    def drain(self):
        if self.event_fd is None:
            return
        while True:
            try:
                b = os.read(self.event_fd, _GPIOEVENT_DATA_SIZE)
                if len(b) < _GPIOEVENT_DATA_SIZE:
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def read_available(self, max_events: int = 20000):
        events = []
        if self.event_fd is None:
            return events
        while len(events) < max_events:
            try:
                raw = os.read(self.event_fd, _GPIOEVENT_DATA_SIZE)
            except BlockingIOError:
                break
            except OSError:
                break
            item = self._decode_event(raw)
            if item is not None:
                events.append(item)
        return events

    def collect(self, timeout_s: float, *, quiet_after_s: float = 0.08, max_events: int = 20000):
        """Collect timestamped transitions without doing any mid-bit sampling.

        Once the first edge arrives, return after a short quiet gap.  The event
        fd is drained in batches on every wake so the small kernel queue does not
        overflow during an ASCII response.
        """
        if self.event_fd is None:
            return []
        deadline = time.monotonic() + max(0.02, float(timeout_s))
        events = []
        last_edge_wall = None
        while time.monotonic() < deadline and len(events) < max_events:
            now = time.monotonic()
            rem = deadline - now
            if events and last_edge_wall is not None:
                quiet_rem = float(quiet_after_s) - (now - last_edge_wall)
                if quiet_rem <= 0:
                    break
                rem = min(rem, quiet_rem)
            if rem <= 0:
                break
            r, _, _ = select.select([self.event_fd], [], [], rem)
            if not r:
                if events:
                    break
                continue
            batch = self.read_available(max_events=max_events - len(events))
            if batch:
                events.extend(batch)
                last_edge_wall = time.monotonic()
        return events


# Backward-compatible name retained for older contract tests/documentation.
FallingEdge = EdgeCapture


class DirectSoftUart:
    def __init__(self, baud: int = DEFAULT_BAUD):
        self.baud = int(baud)
        if self.baud not in OFFICIAL_BAUDS:
            raise ValueError("Direct GPIO SoftUART baud is not supported by SIM800 commissioning")
        self.bit_ns = int(round(1_000_000_000 / self.baud))
        self.gpio = GpioMem()
        self.edge = EdgeCapture(RX_GPIO)
        self._lock_fd = None
        self._rt_enabled = False

    def set_baud(self, baud: int) -> None:
        baud = int(baud)
        if baud not in OFFICIAL_BAUDS:
            raise ValueError(f"Unsupported SIM800 baud: {baud}")
        self.baud = baud
        self.bit_ns = int(round(1_000_000_000 / self.baud))

    def open(self):
        os.makedirs("/run", exist_ok=True)
        self._lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        # Header signal polling and SMS sending share the same GPIO UART.  Wait
        # briefly for the current operation instead of turning a harmless status
        # overlap into a false SMS failure.  The wait is bounded so a crashed
        # owner can never wedge the product indefinitely.
        lock_deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= lock_deadline:
                    raise RuntimeError("SIM800 GPIO SoftUART is busy (another status/SMS operation is still running)")
                time.sleep(0.10)
        self.gpio.open()
        self.gpio.set_input(RX_GPIO)
        self.gpio.set_output(TX_GPIO)
        self.gpio.write(TX_GPIO, 1)
        self.edge.open()
        self.edge.drain()
        # V40 intentionally leaves the RX/capture process on normal scheduling.
        # Real-time priority is enabled only for the few milliseconds of TX.
        self._rt_enabled = False
        gc.disable()
        time.sleep(0.01)
        return self

    def close(self):
        try:
            self.gpio.write(TX_GPIO, 1)
            self.gpio.set_input(TX_GPIO)
        except Exception:
            pass
        self.edge.close()
        self.gpio.close()
        if self._lock_fd is not None:
            try: os.close(self._lock_fd)
            except Exception: pass
            self._lock_fd = None
        try: gc.enable()
        except Exception: pass

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()

    @staticmethod
    def _spin_until(target_ns: int):
        while time.monotonic_ns() < target_ns:
            pass

    def _tx_sched_enter(self):
        state = {"policy": None, "param": None, "affinity": None, "rt": False}
        try:
            state["policy"] = os.sched_getscheduler(0)
            state["param"] = os.sched_getparam(0)
        except Exception:
            pass
        try:
            state["affinity"] = set(os.sched_getaffinity(0))
            cpus = sorted(state["affinity"])
            if cpus:
                os.sched_setaffinity(0, {cpus[0]})
        except Exception:
            pass
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(30))
            state["rt"] = True
        except Exception:
            pass
        return state

    @staticmethod
    def _tx_sched_restore(state):
        try:
            if state.get("policy") is not None:
                os.sched_setscheduler(0, int(state["policy"]), state.get("param") or os.sched_param(0))
        except Exception:
            try: os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
            except Exception: pass
        try:
            if state.get("affinity"):
                os.sched_setaffinity(0, set(state["affinity"]))
        except Exception:
            pass

    def write_bytes(self, payload: bytes):
        """Transmit through the native C timing engine.

        V40 generated every 104 us UART bit from Python.  The user's real
        loopback proved the electrical path while decoded bytes were corrupted.
        The current backend removes Python from TX timing completely.  A tiny native
        helper drives GPIO27 with SCHED_FIFO + direct /dev/gpiomem MMIO.
        """
        if not payload:
            return
        if not os.path.isfile(NATIVE_TX) or not os.access(NATIVE_TX, os.X_OK):
            raise RuntimeError("Native SoftUART TX helper is not installed; run the current Provisioner INSTALL/DEPLOY")
        cmd = [NATIVE_TX, "--gpio", str(TX_GPIO), "--baud", str(self.baud), "--lead-us", "5000", "--hex", bytes(payload).hex()]
        try:
            cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=max(2.0, len(payload) * 12.0 / max(1200, self.baud) + 1.0), check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("native SoftUART TX helper timeout") from exc
        if cp.returncode != 0:
            err = cp.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"native SoftUART TX failed rc={cp.returncode}" + (f": {err}" if err else ""))

    def _decode_events(self, events):
        """Reconstruct 8N1 bytes solely from kernel edge timestamps.

        No Python wakeup has to land in the middle of a bit.  For each detected
        falling start edge we ask what the line level *was* at the ideal sample
        times by replaying timestamped rising/falling transitions.
        """
        if not events:
            return b"", {"events": 0, "frames": 0, "framing_errors": 0}
        events = sorted((int(ts), int(eid)) for ts, eid in events)
        bit = self.bit_ns
        out = bytearray()
        frames = 0
        framing_errors = 0
        i = 0
        n = len(events)
        while i < n:
            # A UART frame can only begin with a falling edge from idle high.
            while i < n and events[i][1] != GPIOEVENT_EVENT_FALLING_EDGE:
                i += 1
            if i >= n:
                break
            start = events[i][0]
            # Ignore a narrow glitch: if a rising edge occurs before the middle
            # of the nominal start bit, this cannot be a valid start bit.
            j = i
            level = 0
            start_mid = start + bit // 2
            while j + 1 < n and events[j + 1][0] <= start_mid:
                j += 1
                level = 1 if events[j][1] == GPIOEVENT_EVENT_RISING_EDGE else 0
            if level != 0:
                i = max(i + 1, j + 1)
                continue

            value = 0
            cursor = i
            level = 0  # start falling edge establishes LOW
            valid = True
            for bidx in range(8):
                sample_t = start + int((1.5 + bidx) * bit)
                while cursor + 1 < n and events[cursor + 1][0] <= sample_t:
                    cursor += 1
                    level = 1 if events[cursor][1] == GPIOEVENT_EVENT_RISING_EDGE else 0
                if level:
                    value |= 1 << bidx
            stop_t = start + int(9.5 * bit)
            while cursor + 1 < n and events[cursor + 1][0] <= stop_t:
                cursor += 1
                level = 1 if events[cursor][1] == GPIOEVENT_EVENT_RISING_EDGE else 0
            if level != 1:
                framing_errors += 1
                valid = False
            frames += 1
            # Keep even a framing-error byte in raw diagnostics; it is valuable
            # for identifying marginal waveforms/baud mismatches.  Valid loopback
            # comparison will naturally reject corrupted data.
            out.append(value)

            # Next legal start is after the stop-bit sampling point.  Preserve a
            # falling edge at exactly ~10 bits (back-to-back byte start).
            next_threshold = start + int(9.70 * bit)
            i += 1
            while i < n and events[i][0] < next_threshold:
                i += 1
        return bytes(out), {"events": len(events), "frames": frames, "framing_errors": framing_errors}

    def _capture_decode(self, timeout: float, *, quiet_after: float = 0.08):
        events = self.edge.collect(timeout, quiet_after_s=quiet_after)
        raw, meta = self._decode_events(events)
        meta["edge_first_ns"] = events[0][0] if events else 0
        meta["edge_last_ns"] = events[-1][0] if events else 0
        return raw, meta

    def _capture_decode_until(self, markers: tuple[bytes, ...], timeout: float, *, quiet_after: float = 0.10):
        """Drain edge events continuously and stop on a decoded marker.

        This is important for SMS: after Ctrl-Z the modem may be quiet for
        seconds before +CMGS.  A fixed "quiet gap means done" rule would return
        too early.  When markers are supplied, marker detection wins; quiet-gap
        early-return is used only for diagnostics with no protocol marker.
        """
        deadline = time.monotonic() + max(0.02, float(timeout))
        events = []
        last_edge_wall = None
        latest_raw = b""
        latest_meta = {"events": 0, "frames": 0, "framing_errors": 0}
        while time.monotonic() < deadline and len(events) < 30000:
            now = time.monotonic()
            rem = deadline - now
            if not markers and events and last_edge_wall is not None:
                quiet_rem = float(quiet_after) - (now - last_edge_wall)
                if quiet_rem <= 0:
                    break
                rem = min(rem, quiet_rem)
            # With protocol markers, wake periodically even during long modem
            # processing gaps so the process remains bounded/responsive.
            rem = min(rem, 0.25 if markers else rem)
            if rem <= 0:
                break
            r, _, _ = select.select([self.edge.event_fd], [], [], rem)
            if not r:
                continue
            batch = self.edge.read_available(max_events=30000-len(events))
            if not batch:
                continue
            events.extend(batch)
            last_edge_wall = time.monotonic()
            latest_raw, latest_meta = self._decode_events(events)
            if markers and any(m and m in latest_raw for m in markers):
                break
        if events and not latest_raw:
            latest_raw, latest_meta = self._decode_events(events)
        latest_meta["edge_first_ns"] = events[0][0] if events else 0
        latest_meta["edge_last_ns"] = events[-1][0] if events else 0
        return latest_raw, latest_meta

    def exchange(self, payload: bytes, timeout: float, *, markers: tuple[bytes, ...] = (), quiet_after: float = 0.10):
        """Transmit from a child while the parent continuously drains RX edges."""
        self.edge.drain()
        original_affinity = None
        try:
            original_affinity = set(os.sched_getaffinity(0))
        except Exception:
            pass
        cpus = sorted(original_affinity or [])
        rx_cpu = cpus[-1] if cpus else None
        rfd, wfd = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(rfd)
                # Child keeps the full inherited CPU set; write_bytes() selects
                # the first CPU and briefly raises only TX to SCHED_FIFO.
                time.sleep(0.004)
                self.write_bytes(payload)
                os.write(wfd, b"1")
            except Exception as exc:
                try: os.write(wfd, ("E:" + str(exc))[:240].encode("utf-8", errors="replace"))
                except Exception: pass
            finally:
                try: os.close(wfd)
                except Exception: pass
                os._exit(0)
        os.close(wfd)
        child_note = b""
        try:
            if rx_cpu is not None and len(cpus) > 1:
                try: os.sched_setaffinity(0, {rx_cpu})
                except Exception: pass
            raw, meta = self._capture_decode_until(markers, timeout, quiet_after=quiet_after)
            try: child_note = os.read(rfd, 240)
            except Exception: child_note = b""
            try: os.waitpid(pid, 0)
            except Exception: pass
        finally:
            if original_affinity:
                try: os.sched_setaffinity(0, original_affinity)
                except Exception: pass
            try: os.close(rfd)
            except Exception: pass
        meta["tx_child"] = child_note.decode("utf-8", errors="replace")
        meta["available_cpus"] = cpus
        meta["rx_cpu"] = rx_cpu
        return raw, meta

    def read_until(self, markers: tuple[bytes, ...], timeout: float, max_bytes: int = 4096) -> bytes:
        raw, _meta = self._capture_decode_until(markers, timeout, quiet_after=0.10)
        return raw[:max_bytes]

    def flush_rx_events(self):
        self.edge.drain()

    def command(self, cmd: str, timeout: float = 1.2) -> bytes:
        markers = (b"\r\nOK\r\n", b"OK\r\n", b"\r\n0\r\n", b"ERROR", b"\r\n4\r\n", b"+CME ERROR:", b"+CMS ERROR:")
        raw, meta = self.exchange(cmd.strip().encode("ascii", errors="ignore") + b"\r", timeout, markers=markers, quiet_after=0.12)
        self._last_command_meta = dict(meta)
        return raw

    def synchronize(self, attempts: int = 8, timeout_per: float = 0.45) -> tuple[bool, bytes]:
        transcript = bytearray()
        for _ in range(max(1, attempts)):
            part = self.command("AT", timeout_per)
            transcript.extend(part)
            if _response_ok(part):
                return True, bytes(transcript)
            time.sleep(0.10)
        return False, bytes(transcript)

    def blind_force_safe_profile(self) -> None:
        """Recover modules whose result codes/echo/baud were previously changed.

        We intentionally do not depend on decoding the response at the current
        rate.  If TX reaches a SIM800 running at this candidate baud, Q0 restores
        result codes, V1 restores text responses, E0 removes echo, then IPR moves
        the modem to the robust product baud.  Wrong candidate rates simply ignore
        these bytes; the next candidate is tried.
        """
        self.flush_rx_events()
        self.write_bytes(b"ATQ0V1E0\r")
        time.sleep(0.22)
        self.flush_rx_events()
        self.write_bytes(f"AT+IPR={SAFE_BAUD}\r".encode("ascii"))
        time.sleep(0.35)
        self.flush_rx_events()
        self.set_baud(SAFE_BAUD)

    def normalize_product_profile(self) -> dict:
        """Apply a deterministic SMS-ready profile once AT is known to work.

        The normal product profile deliberately does NOT reset the RF stack, scan
        operators, or force COPS.  Mature SIM800 projects (TinyGSM/ESPHome/FONA)
        let the modem camp automatically and poll CREG for registration.
        """
        applied = []
        # Q0/V1/E0 make parsing deterministic. IFC=0,0 matches our 3-wire UART.
        # CSCLK=0 prevents the serial interface from sleeping without DTR.
        # CREG=1 enables registration URCs. CMGF/CPMS/CNMI leave the modem ready
        # both to send and to STORE incoming SMS (+CMTI notification).
        commands = (
            "ATQ0", "ATV1", "ATE0", "AT+IFC=0,0", "AT+CSCLK=0", "AT+CMEE=2",
            "AT+CREG=1", "AT+CMGF=1", 'AT+CPMS="SM","SM","SM"',
            "AT+CNMI=2,1,0,0,0",
        )
        for cmd in commands:
            raw = self.command(cmd, 2.2 if cmd.startswith("AT+CPMS") else 1.8)
            if _response_has_error(raw):
                raise RuntimeError(f"SIM800 profile command failed: {cmd}: {_compact(_response_text(raw))}")
            applied.append(cmd)

        if self.baud != SAFE_BAUD:
            raw = self.command(f"AT+IPR={SAFE_BAUD}", 1.8)
            if not _response_ok(raw):
                raise RuntimeError(f"SIM800 accepted AT but fixed-baud switch to {SAFE_BAUD} was not confirmed")
            self.set_baud(SAFE_BAUD)
            time.sleep(0.30)

        ok, verify = self.synchronize(attempts=5, timeout_per=0.55)
        if not ok:
            raise RuntimeError(f"SIM800 profile was written but AT verification at {SAFE_BAUD} baud failed")
        save = self.command("AT&W", 2.0)
        if _response_has_error(save) or not _response_ok(save):
            raise RuntimeError("SIM800 profile works but AT&W did not confirm saving")
        return {"applied": applied, "verify": verify, "saved": True, "baud": SAFE_BAUD}

    def electrical_loopback(self) -> tuple[bool, list[dict], str]:
        samples = []
        pattern = (1, 0, 1, 0, 1, 0, 1)
        self.gpio.set_input(RX_GPIO)
        self.gpio.set_output(TX_GPIO)
        for idx, level in enumerate(pattern):
            self.gpio.write(TX_GPIO, level)
            time.sleep(0.004)
            got = self.gpio.read(RX_GPIO)
            samples.append({"step": idx, "tx": int(level), "rx": int(got)})
        self.gpio.write(TX_GPIO, 1)
        ok = all(x["tx"] == x["rx"] for x in samples)
        if ok:
            return True, samples, "electrical Pin13/GPIO27 -> Pin11/GPIO17 loopback passed"
        mismatches = [x for x in samples if x["tx"] != x["rx"]]
        return False, samples, f"electrical loopback mismatch on {len(mismatches)} of {len(samples)} samples"

    def uart_loopback(self, pattern: bytes) -> tuple[bool, bytes, str, dict]:
        raw, meta = self.exchange(pattern, timeout=2.0, markers=(pattern,), quiet_after=0.10)
        ok = pattern in raw
        if ok:
            diag = "UART loopback passed using native C TX + kernel edge RX"
        elif raw:
            diag = "UART bytes received but decoded pattern is corrupted"
        else:
            diag = "UART loopback received zero decodable bytes"
        return ok, raw, diag, meta

    def loopback(self, pattern: bytes) -> tuple[bool, bytes, str, dict]:
        electrical_ok, samples, electrical_diag = self.electrical_loopback()
        details = {"electrical_ok": electrical_ok, "electrical_samples": samples, "electrical_diagnostic": electrical_diag}
        if not electrical_ok:
            return False, b"", electrical_diag, details
        uart_ok, rx, uart_diag, uart_meta = self.uart_loopback(pattern)
        details.update(uart_meta)
        details["uart_ok"] = uart_ok
        details["uart_diagnostic"] = uart_diag
        return uart_ok, rx, uart_diag, details

def _require_ok(raw: bytes, step: str):
    txt = _response_text(raw)
    if not _response_ok(raw) or _response_has_error(raw):
        raise RuntimeError(f"{step} failed" + (f": {_compact(txt)}" if _compact(txt) else ""))

def _sms_mode_is_one(raw: bytes) -> bool:
    """Require a complete +CMGF: 1 readback AND a final successful result.

    Merely seeing the digit 1 or an echo is not sufficient: software-UART
    framing corruption can otherwise make a PDU-mode modem look text-ready.
    """
    return (bool(re.search(r"(?im)(?:^|[\r\n])\s*\+CMGF:\s*1\s*(?=[\r\n]|$)", _response_text(raw)))
            and _response_ok(raw) and not _response_has_error(raw))


def _ensure_sms_text_mode(uart, *, step: str = 'SMS text mode', timeout: float = 2.5) -> dict:
    """Verify CMGF without treating one damaged SoftUART response as rejection.

    CMGF=1 and CMGF? are idempotent and are safe to repeat strictly *before*
    CMGS. The fast path remains ONE CMGF=1; on a questionable response check
    readback, re-synchronize AT once and retry once. Never ignore an unverified
    mode and never retry the actual SMS submission based on corrupted receipts.
    """
    samples = []
    for attempt in range(2):
        raw = uart.command('AT+CMGF=1', timeout)
        meta = getattr(uart, '_last_command_meta', {}) or {}
        samples.append({'cmd': 'set', 'rx': bytes(raw or b'').hex().upper()[:128],
                        'framing_errors': int(meta.get('framing_errors', 0))})
        if _response_ok(raw) and not _response_has_error(raw):
            return {'confirmed': 'set', 'attempts': attempt + 1}
        readback = uart.command('AT+CMGF?', timeout)
        meta = getattr(uart, '_last_command_meta', {}) or {}
        samples.append({'cmd': 'query', 'rx': bytes(readback or b'').hex().upper()[:128],
                        'framing_errors': int(meta.get('framing_errors', 0))})
        if _sms_mode_is_one(readback):
            return {'confirmed': 'readback', 'attempts': attempt + 1}
        if attempt == 0:
            # Do not reset RF, change the baud, or commission while the UART
            # is held; recover only the command/response synchronization.
            uart.synchronize(attempts=2, timeout_per=0.6)
    raise RuntimeError(f"{step} failed: text mode unconfirmed; "
                       f"UART RX/baud/wiring may be unstable; evidence={json.dumps(samples, separators=(',', ':'))}")


def _cms_error_message(text: str) -> str:
    """Return a useful description for the common SIM800 +CMS ERROR codes."""
    m = re.search(r"\+CMS ERROR:\s*([^\r\n]+)", str(text or ""), re.I)
    if not m:
        return ""
    raw = m.group(1).strip()
    try:
        code = int(raw)
    except ValueError:
        return raw
    known = {
        300: "ME failure", 301: "SMS service of ME reserved", 302: "operation not allowed",
        303: "operation not supported", 304: "invalid PDU mode parameter", 305: "invalid text mode parameter",
        310: "SIM not inserted", 311: "SIM PIN required", 312: "PH-SIM PIN required",
        313: "SIM failure", 314: "SIM busy", 315: "SIM wrong", 316: "SIM PUK required",
        320: "memory failure", 321: "invalid memory index", 322: "memory full",
        330: "SMSC address unknown", 331: "no GSM network service", 332: "GSM network timeout",
        500: "unknown modem/SMS error",
    }
    return f"{code} ({known.get(code, 'SIM800 SMS error')})"


def _parse_registration(text: str) -> int:
    """Parse +CREG? in either <n>,<stat> or the rare single-value form."""
    txt = str(text or "")
    m = re.search(r"\+CREG:\s*\d+\s*,\s*(\d+)", txt, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"\+CREG:\s*(\d+)\s*(?:[\r\n]|$)", txt, re.I)
    return int(m.group(1)) if m else -1


def _query_registration_command(uart, command: str, prefix: str) -> tuple[int, str]:
    """Query one GSM registration domain and parse its <stat> value safely."""
    try:
        raw = _response_text(uart.command(command, 2.2))
    except Exception:
        return -1, ""
    # Handles both +CREG: <n>,<stat> and +CGREG: <n>,<stat> as well as
    # the uncommon single-value response form.
    m = re.search(rf"\+{re.escape(prefix)}:\s*\d+\s*,\s*(\d+)", raw, re.I)
    if m:
        return int(m.group(1)), raw
    m = re.search(rf"\+{re.escape(prefix)}:\s*(\d+)\s*(?:[\r\n]|$)", raw, re.I)
    return (int(m.group(1)) if m else -1), raw


def _rssi_dbm(rssi):
    """Return SIMCom AT+CSQ RSSI as an approximate dBm value.

    SIM800 reports 0=-115 dBm or less, 1=-111 dBm, 2..30 in 2 dB
    increments from -110 to -54 dBm, 31=-52 dBm or greater, 99=unknown.
    """
    try:
        value = int(rssi)
    except Exception:
        return None
    if value == 99:
        return None
    if value <= 0:
        return -115
    if value == 1:
        return -111
    if 2 <= value <= 30:
        return -110 + (value - 2) * 2
    if value >= 31:
        return -52
    return None


def _rssi_percent(rssi):
    try:
        value = int(rssi)
    except Exception:
        return None
    if value == 99:
        return None
    if not 0 <= value <= 31:
        return None
    return max(0, min(100, round(value * 100 / 31)))


def _query_signal(uart) -> dict:
    """Read the complete GSM registration/RF state without changing selection."""
    creg_stat, creg_raw = _query_registration_command(uart, "AT+CREG?", "CREG")
    cgreg_stat, cgreg_raw = _query_registration_command(uart, "AT+CGREG?", "CGREG")

    signal_percent = None
    rssi = None
    csq_raw = ""
    csq_samples = []
    csq_responses = []
    # A single CSQ=0 while the RF stack is still camping is not enough to
    # declare the antenna dead. Sample a few times and keep any measurable
    # reading. The explicit recovery path below uses CNETSCAN to prove whether
    # GSM cells are actually visible.
    for sample_index in range(3):
        try:
            sample_raw = _response_text(uart.command("AT+CSQ", 2.5))
        except Exception:
            sample_raw = ""
        if sample_raw:
            csq_responses.append(sample_raw)
        m = re.search(r"\+CSQ:\s*(\d+)\s*,", sample_raw, re.I)
        if m:
            value = int(m.group(1))
            csq_samples.append(value)
            rssi = value
            if 0 < value <= 31:
                break
        if sample_index < 2:
            time.sleep(0.22)
    csq_raw = csq_responses[-1] if csq_responses else ""
    measurable = [value for value in csq_samples if 0 < int(value) <= 31]
    if measurable:
        rssi = measurable[-1]
    if rssi is not None:
        signal_percent = _rssi_percent(rssi)

    operator = ""
    cops_mode = None
    cops_format = None
    cops_raw = ""
    try:
        cops_raw = _response_text(uart.command("AT+COPS?", 3.2))
        # +COPS: <mode>[,<format>,<oper>[,<AcT>]]
        m = re.search(r'\+COPS:\s*(\d+)(?:\s*,\s*(\d+)\s*,\s*"([^"]*)")?', cops_raw, re.I)
        if m:
            cops_mode = int(m.group(1))
            cops_format = int(m.group(2)) if m.group(2) is not None else None
            operator = (m.group(3) or "").strip()
    except Exception:
        pass

    cfun = None
    cfun_raw = ""
    try:
        cfun_raw = _response_text(uart.command("AT+CFUN?", 2.5))
        m = re.search(r"\+CFUN:\s*(\d+)", cfun_raw, re.I)
        cfun = int(m.group(1)) if m else None
    except Exception:
        pass

    band = ""
    band_raw = ""
    try:
        band_raw = _response_text(uart.command("AT+CBAND?", 2.8))
        m = re.search(r'\+CBAND:\s*"?([^"\r\n,]+)"?', band_raw, re.I)
        if m:
            band = m.group(1).strip()
    except Exception:
        pass

    vbat_mv = None
    cbc_raw = ""
    try:
        cbc_raw = _response_text(uart.command("AT+CBC", 2.5))
        m = re.search(r"\+CBC:\s*\d+\s*,\s*\d+\s*,\s*(\d+)", cbc_raw, re.I)
        if m:
            vbat_mv = int(m.group(1))
    except Exception:
        pass

    call_ready = None
    ccalr_raw = ""
    try:
        ccalr_raw = _response_text(uart.command("AT+CCALR?", 2.5))
        m = re.search(r"\+CCALR:\s*(\d+)", ccalr_raw, re.I)
        if m:
            call_ready = int(m.group(1)) == 1
    except Exception:
        pass

    registration_source = "CREG"
    effective_stat = creg_stat
    if creg_stat not in (1, 5):
        if cgreg_stat in (1, 5):
            effective_stat = cgreg_stat
            registration_source = "CGREG"
        # Do not treat CSQ=0 as proof of usable registration. It is <= -115 dBm.
        elif operator and rssi is not None and 0 < int(rssi) <= 31:
            effective_stat = 1
            registration_source = "COPS"
        elif call_ready is True:
            effective_stat = 1
            registration_source = "CCALR"

    if effective_stat == 1:
        network = "registered"
    elif effective_stat == 5:
        network = "roaming"
    elif creg_stat == 3 or cgreg_stat == 3:
        network = "denied"
    elif creg_stat == 2 or cgreg_stat == 2:
        network = "searching"
    elif creg_stat == 0 or cgreg_stat == 0:
        network = "not_registered"
    else:
        network = "unknown"

    return {
        "registration": creg_stat,
        "packet_registration": cgreg_stat,
        "effective_registration": effective_stat,
        "registration_source": registration_source,
        "network": network,
        "signal_percent": signal_percent,
        "rssi": rssi,
        "rssi_dbm": _rssi_dbm(rssi),
        "operator": operator,
        "cops_mode": cops_mode,
        "cops_format": cops_format,
        "cfun": cfun,
        "band": band,
        "vbat_mv": vbat_mv,
        "call_ready": call_ready,
        "creg_response": creg_raw,
        "cgreg_response": cgreg_raw,
        "cops_response": cops_raw,
        "csq_response": csq_raw,
        "csq_samples": csq_samples,
        "cfun_response": cfun_raw,
        "band_response": band_raw,
        "cbc_response": cbc_raw,
        "ccalr_response": ccalr_raw,
    }



def _parse_cpin(text: str) -> str:
    m = re.search(r"\+CPIN:\s*([^\r\n]+)", str(text or ""), re.I)
    return m.group(1).strip().upper() if m else "unknown"


def _query_creg_fast(uart) -> dict:
    """One authoritative circuit-switched registration query for SMS/voice."""
    raw = _response_text(uart.command("AT+CREG?", 2.2))
    stat = _parse_registration(raw)
    mapping = {0: "not_registered", 1: "registered", 2: "searching", 3: "denied", 4: "unknown", 5: "roaming"}
    return {"registration": stat, "effective_registration": stat, "registration_source": "CREG",
            "network": mapping.get(stat, "unknown"), "creg_response": raw}


def _query_csq_fast(uart) -> dict:
    raw = _response_text(uart.command("AT+CSQ", 2.2))
    m = re.search(r"\+CSQ:\s*(\d+)\s*,", raw, re.I)
    rssi = int(m.group(1)) if m else None
    return {"rssi": rssi, "rssi_dbm": _rssi_dbm(rssi), "signal_percent": _rssi_percent(rssi), "csq_response": raw}


def _query_operator_fast(uart) -> dict:
    raw = _response_text(uart.command("AT+COPS?", 3.0))
    m = re.search(r'\+COPS:\s*(\d+)(?:\s*,\s*(\d+)\s*,\s*"([^"]*)")?', raw, re.I)
    return {"operator": (m.group(3) or "").strip() if m else "", "cops_response": raw,
            "cops_mode": int(m.group(1)) if m else None}


def _prepare_outbound_sms_fast(uart) -> dict:
    """Fast, bounded preparation for *outgoing* CMGS sessions.

    Incoming-message CPMS/CNMI, call setup, audio mode and other optional
    configuration have no role in submitting outbound SMS, yet each can cost
    a serial timeout in bit-banged GPIO transports. An already synchronized
    modem only needs a READY SIM and SMS text mode; the caller configures
    UCS2/GSM encoding once per batch. Never reset RF or select operators here.
    """
    cpin = _response_text(uart.command('AT+CPIN?', 2.5))
    status = _parse_cpin(cpin)
    if status != 'READY':
        raise RuntimeError('SIM not ready: ' + (status or _compact(cpin) or 'unknown'))
    _ensure_sms_text_mode(uart, step='outgoing SMS text mode')
    return {'sim': status}


def _prepare_sms_runtime(uart) -> dict:
    """Fast normal boot preparation.  Never resets RF and never scans operators."""
    # Quality-of-life features are optional. Different SIM800L firmware
    # revisions may reject these despite supporting outgoing AT+CMGS SMS.
    for cmd in ("ATQ0", "ATV1", "ATE0", "AT+CMEE=2", "AT+IFC=0,0", "AT+CSCLK=0"):
        try:
            uart.command(cmd, 1.7)
        except Exception:
            pass

    # Full functionality is normally 1.  Only correct an actually disabled RF
    # state; do not use CFUN=1,1 because that restarts the modem and delays camp.
    cfun_raw = _response_text(uart.command("AT+CFUN?", 2.0))
    m = re.search(r"\+CFUN:\s*(\d+)", cfun_raw, re.I)
    cfun = int(m.group(1)) if m else None
    if cfun is not None and cfun != 1:
        _require_ok(uart.command("AT+CFUN=1", 8.0), "full modem functionality")
        time.sleep(2.0)

    cpin_raw = _response_text(uart.command("AT+CPIN?", 2.5))
    sim = _parse_cpin(cpin_raw)
    if sim == "READY":
        # This mirrors the simple, proven flow used by ESPHome/TinyGSM-style
        # integrations: enable registration reporting, text SMS and incoming
        # message storage/notification, then let the modem camp automatically.
        # The only mandatory setup for OUTGOING messages is text mode.
        # CPMS/CNMI configure incoming message storage/notifications; some
        # SIM800 firmware/SIM combinations reject them even though CMGS works.
        _ensure_sms_text_mode(uart, step='outgoing SMS text mode')
        for cmd in ("AT+CREG=1", 'AT+CPMS="SM","SM","SM"', "AT+CNMI=2,1,0,0,0"):
            try:
                uart.command(cmd, 2.5)
            except Exception:
                pass
    out = {"sim": sim, "cfun": cfun, "cpin_response": cpin_raw, "cfun_response": cfun_raw}
    try:
        out.update(_query_creg_fast(uart))
    except Exception as exc:
        # CREG polling is diagnostic; it is not a prerequisite for CMGS.
        out.update(registration=-1, registration_error=str(exc)[:160])
    return out


def _wait_for_network_proven(uart, timeout_s: float = 60.0, poll_s: float = 0.8) -> dict:
    """Wait for CREG=1/5 without CNETSCAN, COPS forcing, or RF resets.

    TinyGSM's generic waitForNetwork repeatedly asks the registration state;
    ESPHome's SIM800 component likewise loops AT+CREG? and checks CSQ only once
    registered.  This keeps the modem free to perform its own automatic camp.
    """
    deadline = time.monotonic() + max(5.0, float(timeout_s))
    last = {"registration": -1, "effective_registration": -1, "registration_source": "CREG", "network": "unknown"}
    polls = 0
    while time.monotonic() < deadline:
        polls += 1
        try:
            last = _query_creg_fast(uart)
        except Exception as exc:
            last = {"registration": -1, "effective_registration": -1, "registration_source": "CREG", "network": "unknown", "creg_error": str(exc)}
        stat = int(last.get("registration", -1))
        if stat in (1, 5):
            last["network_ready"] = True
            last["registration_confirmed"] = True
            last["registration_polls"] = polls
            try: last.update(_query_csq_fast(uart))
            except Exception: pass
            try: last.update(_query_operator_fast(uart))
            except Exception: pass
            return last
        if stat == 3:
            last["network_ready"] = False
            last["registration_confirmed"] = False
            last["registration_polls"] = polls
            last["registration_error"] = "GSM registration denied by operator/SIM"
            try: last.update(_query_csq_fast(uart))
            except Exception: pass
            return last
        time.sleep(max(0.25, float(poll_s)))

    last["network_ready"] = False
    last["registration_confirmed"] = False
    last["registration_polls"] = polls
    last["registration_timeout"] = True
    try: last.update(_query_csq_fast(uart))
    except Exception: pass
    return last


def _network_survey(uart, timeout_s: float = 50.0) -> dict:
    """Run SIM800's documented GSM cell survey and return RF evidence.

    AT+CNETSCAN is a SIM800 vendor command whose documented maximum response
    time is 45 seconds.  Unlike CSQ, which can legitimately read zero while the
    modem is not camped, a returned cell list proves that the RF path can hear
    GSM/2G carriers.
    """
    result = {
        "rf_scan_performed": False,
        "rf_detected": None,
        "rf_cell_count": 0,
        "rf_best_rxlev": None,
        "rf_best_operator": "",
        "rf_cells": [],
        "cnetscan_response": "",
        "rf_scan_error": "",
    }
    try:
        setup = _response_text(uart.command("AT+CNETSCAN=0", 3.0))
        if _response_has_error(setup.encode("latin-1", errors="ignore")):
            result["rf_scan_error"] = _compact(setup) or "CNETSCAN format command rejected"
            return result
        raw = _response_text(uart.command("AT+CNETSCAN", max(46.0, min(55.0, float(timeout_s)))))
        result["cnetscan_response"] = raw[-2200:]
        cells = []
        pattern = re.compile(
            r'Operator:"([^"]*)"\s*,\s*MCC:(\d+)\s*,\s*MNC:(\d+)\s*,\s*Rxlev:(\d+)\s*,\s*Cellid:([0-9A-Fa-f]+)\s*,\s*Arfcn:(\d+)',
            re.I,
        )
        for match in pattern.finditer(raw):
            cells.append({
                "operator": match.group(1).strip(),
                "mcc": match.group(2),
                "mnc": match.group(3),
                "rxlev": int(match.group(4)),
                "cellid": match.group(5).upper(),
                "arfcn": int(match.group(6)),
            })
        result["rf_scan_performed"] = True
        result["rf_detected"] = bool(cells)
        result["rf_cell_count"] = len(cells)
        result["rf_cells"] = sorted(cells, key=lambda item: int(item.get("rxlev", -1)), reverse=True)[:8]
        if cells:
            best = max(cells, key=lambda item: int(item.get("rxlev", -1)))
            result["rf_best_rxlev"] = int(best.get("rxlev", 0))
            result["rf_best_operator"] = str(best.get("operator") or "")
        elif _response_has_error(raw.encode("latin-1", errors="ignore")):
            result["rf_scan_error"] = _compact(raw)
        return result
    except Exception as exc:
        result["rf_scan_error"] = str(exc)
        return result

def _recover_gsm_network(uart, timeout_s: float = 125.0) -> dict:
    """Recover GSM attach using SIMCom-documented RF/network primitives.

    This path runs only for explicit Test/Send operations, never from the
    lightweight header poll.  The sequence distinguishes a transient CSQ=0
    from a real no-cell condition using AT+CNETSCAN, and can reset a stuck RF
    stack with AT+CFUN=1,1 before asking for automatic operator selection.
    """
    actions = []
    before = _query_signal(uart)
    if before.get("network") in ("registered", "roaming"):
        before["recovery_actions"] = actions
        return before

    cfun = before.get("cfun")
    if cfun != 1:
        raw = uart.command("AT+CFUN=1", 10.0)
        if _response_ok(raw) and not _response_has_error(raw):
            actions.append("CFUN=1")
            time.sleep(4.0)
            before = _query_signal(uart)

    # Keep the quad-band module in automatic/all-band mode.  Changing CBAND can
    # require the RF stack to restart, so remember whether we actually changed it.
    band_changed = False
    try:
        supported = _response_text(uart.command("AT+CBAND=?", 3.0))
        current = _response_text(uart.command("AT+CBAND?", 3.0))
        if "ALL_BAND" in supported.upper() and "ALL_BAND" not in current.upper():
            raw = uart.command('AT+CBAND="ALL_BAND"', 4.0)
            if _response_ok(raw) and not _response_has_error(raw):
                actions.append("CBAND=ALL_BAND")
                band_changed = True
    except Exception:
        pass

    # CSQ=0 can be a transient uncamped state.  If it persists, restart the RF
    # stack once using SIMCom's documented full-function reset.  Fixed IPR at the selected rate
    # was saved during commissioning, so the UART comes back deterministically.
    if before.get("rssi") == 0 or band_changed:
        try:
            uart.command("AT+CFUN=1,1", 12.0)
            actions.append("CFUN=1,1")
            time.sleep(7.0)
            ok, _raw = uart.synchronize(attempts=10, timeout_per=0.75)
            if ok:
                actions.append("AT_AFTER_RESET")
                for cmd in ("ATQ0", "ATV1", "ATE0", "AT+CMEE=2", "AT+IFC=0,0", "AT+CSCLK=0"):
                    try:
                        uart.command(cmd, 1.5)
                    except Exception:
                        pass
                before = _query_signal(uart)
            else:
                actions.append("NO_AT_AFTER_RESET")
        except Exception as exc:
            actions.append("CFUN_RESET_ERROR")
            before["rf_reset_error"] = str(exc)

    if before.get("network") in ("registered", "roaming"):
        before["recovery_actions"] = actions
        return before

    survey = {}
    # When CSQ is still zero/unknown, use the modem's actual cell survey before
    # making any claim about antenna or 2G coverage.
    if before.get("rssi") in (0, 99, None):
        survey = _network_survey(uart, timeout_s=50.0)
        actions.append("CNETSCAN")
        before.update(survey)
        if survey.get("rf_detected"):
            actions.append(f"CELLS={survey.get('rf_cell_count', 0)}")
        elif survey.get("rf_scan_performed"):
            # The modem itself completed a GSM survey and found no cells.  Do not
            # keep hammering COPS for two minutes; return the authoritative RF
            # diagnosis so the UI can distinguish it from a mere CSQ=0 sample.
            before["recovery_actions"] = actions
            return before

    # If RF is measurable (CSQ>0) or a network survey actually saw GSM cells,
    # request automatic operator selection and allow SIMCom's long response time.
    rf_evidence = before.get("rssi") not in (0, 99, None) or bool(before.get("rf_detected"))
    if rf_evidence:
        try:
            raw = uart.command("AT+COPS=0", max(30.0, min(120.0, float(timeout_s))))
            if _response_ok(raw) and not _response_has_error(raw):
                actions.append("COPS=0")
            else:
                actions.append("COPS=0_WAIT")
        except Exception:
            actions.append("COPS=0_WAIT")

        deadline = time.monotonic() + 20.0
        last = _query_signal(uart)
        while time.monotonic() < deadline:
            if last.get("network") in ("registered", "roaming"):
                break
            time.sleep(1.5)
            last = _query_signal(uart)
        # Preserve survey evidence across the final registration snapshot.
        for key, value in survey.items():
            last[key] = value
        last["recovery_actions"] = actions
        return last

    before["recovery_actions"] = actions
    return before

def _wait_for_sms_network(uart, timeout_s: float = 30.0, *, allow_auto_select: bool = True) -> dict:
    """Wait for GSM service without rejecting SMS only because CREG is stale.

    Some SIM800 firmware/SIM combinations keep CREG at 0/2 while CGREG or COPS
    already proves usable service. The old implementation aborted before CMGS
    and produced a misleading registration timeout. This version accepts CREG,
    CGREG or a selected operator with measurable RF signal. If none becomes
    conclusive by the deadline, AT+CMGS is allowed to make the final decision.
    """
    deadline = time.monotonic() + max(4.0, float(timeout_s))
    last = {
        "registration": -1, "packet_registration": -1,
        "effective_registration": -1, "network": "unknown",
        "signal_percent": None, "operator": "",
    }
    first = time.monotonic()
    auto_select_requested = False
    while time.monotonic() < deadline:
        last = _query_signal(uart)
        if str(last.get("network")) in ("registered", "roaming"):
            last["registration_confirmed"] = True
            return last
        if int(last.get("registration", -1)) == 3 and int(last.get("packet_registration", -1)) == 3:
            raise RuntimeError("GSM network registration was denied by the operator/SIM")
        elapsed = time.monotonic() - first
        # If the SIM is READY but it has not attached yet, explicitly request
        # automatic operator selection once.  AT+COPS=0 is the standard SIM800
        # recovery path after a power-supply change or a stale manual selection.
        if allow_auto_select and elapsed >= 5.0 and not auto_select_requested:
            auto_select_requested = True
            try:
                uart.command("AT+COPS=0", 120.0)
            except Exception:
                pass
            # AT+COPS write may legitimately take up to the full SIMCom window.
            # Always re-query after it finishes/times out instead of returning the
            # stale pre-COPS CREG/CSQ snapshot.
            try:
                last = _query_signal(uart)
                if str(last.get("network")) in ("registered", "roaming"):
                    last["registration_confirmed"] = True
                    return last
            except Exception:
                pass
        if elapsed >= 6.0:
            rssi = last.get("rssi")
            if str(last.get("operator") or "").strip() and rssi is not None and 0 < int(rssi) <= 31:
                last["network"] = "registered"
                last["registration_source"] = "COPS"
                last["registration_confirmed"] = False
                return last
        time.sleep(1.5)

    # Let CMGS provide the real SMS/network error instead of returning a false
    # pre-check failure based only on an inconsistent registration query.
    last["registration_confirmed"] = False
    last["registration_warning"] = "Registration unconfirmed before CMGS; continuing with modem-authoritative send"
    return last


def _status_at_safe_baud(baud=None, *, attempts=4) -> dict:
    """Read-only status query at a selected UART baud, without altering IPR.

    The GPIO helper is a separate root process: all status polling is bounded,
    and an incorrect stored baud cannot permanently strand an online modem.
    """
    selected_baud = int(baud if baud is not None else SAFE_BAUD)
    try:
        with DirectSoftUart(selected_baud) as uart:
            ok, raw = uart.synchronize(attempts=attempts, timeout_per=0.55)
            if not ok:
                return {
                    "success": False, "module": "offline", "sim": "unknown", "network": "unknown",
                    "signal_percent": None, "baud": selected_baud, "backend": BACKEND,
                    "raw_rx": _response_text(raw)[-220:], "raw_rx_hex": raw[-120:].hex(" ").upper(),
                    "error": f"No AT response at the configured {selected_baud} baud",
                }
            # Keep response format deterministic without changing network selection.
            for cmd in ("ATQ0", "ATV1", "ATE0", "AT+CMEE=2", "AT+IFC=0,0", "AT+CSCLK=0"):
                uart.command(cmd, 1.4)
            cpin_raw = _response_text(uart.command("AT+CPIN?", 2.2))
            m = re.search(r"\+CPIN:\s*([^\r\n]+)", cpin_raw, re.I)
            sim = m.group(1).strip().upper() if m else "unknown"
            sig = _query_signal(uart)
            out = {
                "success": True, "module": "online", "sim": sim,
                "network": sig["network"], "baud": selected_baud, "backend": BACKEND,
                "raw_rx": _response_text(raw)[-220:], "error": "",
            }
            out.update(sig)
            return out
    except Exception as exc:
        return {
            "success": False, "module": "offline", "sim": "unknown", "network": "unknown",
            "signal_percent": None, "baud": selected_baud, "backend": BACKEND, "error": str(exc),
        }


def do_preflight(args) -> int:
    out = {
        "success": False, "backend": BACKEND,
        "tx_gpio": TX_GPIO, "rx_gpio": RX_GPIO, "tx_pin": TX_PIN, "rx_pin": RX_PIN,
        "baud": int(args.baud), "gpiomem": "", "gpiochip": "", "rt": False,
    }
    try:
        if not os.path.isfile(NATIVE_TX) or not os.access(NATIVE_TX, os.X_OK):
            raise RuntimeError("Native TX helper missing; run the current Provisioner INSTALL/DEPLOY")
        cp = subprocess.run([NATIVE_TX, "--selftest", "--gpio", str(TX_GPIO), "--baud", str(args.baud)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2.0, check=False)
        if cp.returncode != 0:
            raise RuntimeError("Native TX helper self-test failed")
        with DirectSoftUart(int(args.baud)) as uart:
            out.update(success=True, gpiomem=uart.gpio.path, gpiochip=uart.edge.chip_path, rt=uart._rt_enabled,
                       native_tx=NATIVE_TX, native_tx_selftest=cp.stdout.decode("utf-8", errors="replace").strip(),
                       tx_level=uart.gpio.read(TX_GPIO), rx_level=uart.gpio.read(RX_GPIO))
        emit(out); return 0
    except Exception as exc:
        out["error"] = str(exc); emit(out); return 2


def do_loopback(args) -> int:
    pattern = b"NIAWELL_GPIO_LOOP_V44\r"
    base = {"success": False, "test": "native-tx-loopback-v42", "backend": BACKEND,
            "tx_gpio": TX_GPIO, "rx_gpio": RX_GPIO, "tx_pin": TX_PIN, "rx_pin": RX_PIN, "baud": int(args.baud)}

    # Stage 1: static electrical loopback.  No gpiochip event API, no UART timing,
    # no fork and no realtime scheduler are involved.
    gm = GpioMem()
    electrical_samples = []
    try:
        gm.open()
        gm.set_input(RX_GPIO)
        gm.set_output(TX_GPIO)
        for idx, level in enumerate((1, 0, 1, 0, 1, 0, 1)):
            gm.write(TX_GPIO, level)
            time.sleep(0.005)
            got = gm.read(RX_GPIO)
            electrical_samples.append({"step": idx, "tx": int(level), "rx": int(got)})
        gm.write(TX_GPIO, 1)
        electrical_ok = all(x["tx"] == x["rx"] for x in electrical_samples)
        base.update(electrical_ok=electrical_ok, electrical_samples=electrical_samples, gpiomem=gm.path)
        if not electrical_ok:
            base.update(stage="electrical", uart_ok=False,
                        error="Electrical GPIO loopback failed before UART timing",
                        diagnostic="Pin13/GPIO27 HIGH/LOW did not follow on Pin11/GPIO17")
            emit(base); return 2
    except Exception as exc:
        base.update(stage="electrical", electrical_ok=False, uart_ok=False, error=str(exc))
        emit(base); return 2
    finally:
        try: gm.write(TX_GPIO, 1)
        except Exception: pass
        try: gm.set_input(TX_GPIO)
        except Exception: pass
        gm.close()

    # Stage 2: actual UART loopback. The current backend uses native C TX and kernel-edge RX.
    # fork bug by separating TX and RX onto different CPUs on Pi 3A+/Zero2W.
    try:
        with DirectSoftUart(int(args.baud)) as uart:
            ok, rx, diag, meta = uart.uart_loopback(pattern)
            base.update(raw_rx=rx.decode("latin-1", errors="replace")[-300:],
                        raw_rx_hex=rx[-200:].hex(" ").upper(), diagnostic=diag,
                        gpiochip=uart.edge.chip_path, rt=uart._rt_enabled,
                        uart_ok=ok, **meta)
            if ok:
                base.update(success=True, result="LOOPBACK PASS", stage="uart")
                emit(base); return 0
            base["stage"] = "uart"
            base["error"] = "Electrical loopback PASS, but UART timing loopback failed: " + diag
            emit(base); return 2
    except Exception as exc:
        base.update(stage="uart", uart_ok=False, error=str(exc))
        emit(base); return 2


def _commission_sim800(preferred_baud: int, *, startup_wait: float = 4.2, include_sim: bool = True) -> dict:
    """Find the modem and normalize it to the requested fixed-baud profile.

    Recovery deliberately continues after garbage/echo-only RX.  Older code
    stopped scanning as soon as *any* byte was seen, which could strand a healthy
    SIM800 at the wrong baud or in Q1/V0 mode.
    """
    attempts = []
    best_raw = b""
    first = True
    for baud in _scan_bauds(preferred_baud):
        try:
            with DirectSoftUart(baud) as uart:
                if first and startup_wait > 0:
                    # SIMCom recommends 3-5 s before the first AT when autobaud is enabled.
                    time.sleep(float(startup_wait))
                first = False

                # At low rates we can decode directly. At high rates, TX is still
                # accurate but Python edge draining may lose events; the blind
                # safe-baud recovery below does not depend on high-rate RX.
                raw = b""
                ok = False
                if baud <= 19200:
                    ok, raw = uart.synchronize(attempts=6 if baud == SAFE_BAUD else 5, timeout_per=0.70)
                    if len(raw) > len(best_raw):
                        best_raw = raw
                attempts.append({"baud": baud, "direct_ok": bool(ok), "rx_hex": raw[-64:].hex(" ").upper()})

                if not ok:
                    # Critical UART recovery: even if the RX decoder cannot make
                    # sense of the current rate, force Q0/V1/E0 and IPR=the configured baud by TX.
                    # If this is the modem's real baud it will move to the selected baud.
                    # 9600-baud RX timing must still be verified on the actual Pi.
                    uart.blind_force_safe_profile()
                    # Give SIM800 time to apply IPR and settle before checking the new rate.
                    time.sleep(0.55)
                    ok, recovered = uart.synchronize(attempts=9, timeout_per=0.75)
                    raw += recovered
                    if len(raw) > len(best_raw):
                        best_raw = raw
                    attempts[-1]["forced_configured_baud_ok"] = bool(ok)
                    attempts[-1]["forced_rx_hex"] = recovered[-64:].hex(" ").upper()

                if not ok:
                    continue

                # Link is proven. Make all future boots deterministic and safe.
                profile = uart.normalize_product_profile()
                result = {
                    "success": True, "module": "online", "baud": SAFE_BAUD,
                    "backend": BACKEND, "commissioned": True, "profile_saved": True,
                    "raw_rx": _response_text(raw)[-300:], "raw_rx_hex": raw[-200:].hex(" ").upper(),
                    "tx_gpio": TX_GPIO, "rx_gpio": RX_GPIO, "tx_pin": TX_PIN, "rx_pin": RX_PIN,
                    "attempts": attempts,
                    "diagnostic": f"SIM800 recovered and normalized: Q0/V1/E0, no flow control, sleep off, fixed {SAFE_BAUD} baud, AT&W saved."
                }
                if include_sim:
                    cpin = uart.command("AT+CPIN?", 2.5)
                    ctext = _response_text(cpin)
                    m = re.search(r"\+CPIN:\s*([^\r\n]+)", ctext, re.I)
                    result["sim"] = m.group(1).strip().upper() if m else "unknown"
                    if "+CME ERROR:" in ctext:
                        result["sim"] = "ERROR"
                        result["diagnostic"] += "  " + _compact(ctext)
                return result
        except Exception as exc:
            attempts.append({"baud": baud, "exception": str(exc)})
            continue

    return {
        "success": False, "module": "offline", "sim": "unknown", "baud": None,
        "backend": BACKEND, "raw_rx": _response_text(best_raw)[-300:],
        "raw_rx_hex": best_raw[-200:].hex(" ").upper(), "attempts": attempts,
        "error": "SIM800 could not be commissioned at any supported/autobaud rate",
        "diagnostic": f"Current backend tried AT and Q0/V1/E0 recovery with a fixed {SAFE_BAUD}-baud profile. Verify TX/RX levels, wiring and power if this fails."
    }


def do_prepare(args) -> int:
    try:
        with DirectSoftUart(SAFE_BAUD) as uart:
            ok, raw = uart.synchronize(attempts=4, timeout_per=0.55)
            if not ok:
                emit({"success": False, "module": "offline", "sim": "unknown", "network": "unknown",
                      "baud": SAFE_BAUD, "backend": BACKEND, "error": f"No AT response at configured {SAFE_BAUD} baud"})
                return 2
            prepared = _prepare_sms_runtime(uart)
            out = {"success": True, "module": "online", "baud": SAFE_BAUD, "backend": BACKEND,
                   "raw_rx": _response_text(raw)[-180:], "error": ""}
            out.update(prepared)
            try: out.update(_query_csq_fast(uart))
            except Exception: pass
            emit(out)
            return 0
    except Exception as exc:
        emit({"success": False, "module": "offline", "sim": "unknown", "network": "unknown",
              "baud": SAFE_BAUD, "backend": BACKEND, "error": str(exc)})
        return 2


def do_attach(args) -> int:
    try:
        with DirectSoftUart(SAFE_BAUD) as uart:
            ok, raw = uart.synchronize(attempts=4, timeout_per=0.55)
            if not ok:
                emit({"success": False, "module": "offline", "sim": "unknown", "network": "unknown",
                      "baud": SAFE_BAUD, "backend": BACKEND, "error": "No AT response while waiting for GSM registration"})
                return 2
            prepared = _prepare_sms_runtime(uart)
            out = {"success": True, "module": "online", "baud": SAFE_BAUD, "backend": BACKEND,
                   "sim": prepared.get("sim", "unknown"), "error": ""}
            if str(out["sim"]).upper() != "READY":
                out.update(prepared)
                emit(out)
                return 0
            net = _wait_for_network_proven(uart, timeout_s=60.0, poll_s=0.8)
            out.update(net)
            emit(out)
            return 0
    except Exception as exc:
        emit({"success": False, "module": "offline", "sim": "unknown", "network": "unknown",
              "baud": SAFE_BAUD, "backend": BACKEND, "error": str(exc)})
        return 2


def do_probe(args) -> int:
    # CLI compatibility: quick commission, prepare SMS runtime, then wait for
    # automatic CREG registration.  No deep scan/reset is used in normal flow.
    at = _commission_sim800(int(args.baud), startup_wait=0.0, include_sim=False)
    if not at.get("success"):
        emit(at)
        return 2
    return do_attach(args)


def do_status(args) -> int:
    # Common failure: SIM800 was previously commissioned to 2400/4800 while
    # HMI expects 9600. Try a bounded, non-destructive AT detection; only the
    # HMI persists the detected baud after the full status query succeeds.
    configured = int(args.baud)
    st = _status_at_safe_baud(configured)
    checked = [configured]
    if not st.get("success") and "No AT response" in str(st.get("error") or ""):
        for baud in (9600, 2400, 4800, 19200):
            if baud in checked:
                continue
            checked.append(baud)
            recovered = _status_at_safe_baud(baud, attempts=2)
            if recovered.get("success"):
                recovered["autodetected_baud"] = True
                recovered["configured_baud"] = configured
                st = recovered
                break
            # A genuine GPIO/permission failure is not a baud mismatch.
            if "No AT response" not in str(recovered.get("error") or ""):
                st = recovered
                break
    st["tested_bauds"] = checked
    emit(st)
    return 0 if st.get("success") else 2


def do_at(args) -> int:
    """Acquire a real AT/OK link without declaring a cold SIM800 dead too early.

    V82 shortened the recovery grace to one second.  That was too aggressive for
    a cold/autobaud SIM800 and could regress a unit that had already proven AT,
    CPIN and SIM READY in the previous build.  First try the saved product baud;
    only if that fails, allow the modem a full cold-start/autobaud grace and run
    the multi-baud recovery/normalisation path.
    """
    fast_raw = b""
    fast_error = ""
    try:
        with DirectSoftUart(SAFE_BAUD) as uart:
            ok, fast_raw = uart.synchronize(attempts=7, timeout_per=0.70)
            if ok:
                emit({"success": True, "module": "online", "baud": SAFE_BAUD, "backend": BACKEND,
                      "result": "OK", "at_path": "saved-baud",
                      "raw_rx": _response_text(fast_raw)[-220:],
                      "raw_rx_hex": fast_raw[-160:].hex(" ").upper()})
                return 0
    except Exception as exc:
        fast_error = str(exc)

    # SIM800 autobaud/cold boot is not instantaneous.  V81 used a 4.2 s grace
    # and was observed on the real charger reaching AT -> OK / SIM READY.
    # Restore a conservative 4.8 s grace before deciding the link is invalid.
    st = _commission_sim800(int(args.baud), startup_wait=4.8, include_sim=False)
    st["at_path"] = "cold-autobaud-recovery"
    if fast_raw and not st.get("raw_rx_hex"):
        st["fast_raw_rx_hex"] = fast_raw[-160:].hex(" ").upper()
    if fast_error:
        st["fast_path_error"] = fast_error
    if st.get("success"):
        st["result"] = "OK"
    emit(st)
    return 0 if st.get("success") else 2


def do_send(args) -> int:
    phone = _normalize_phone(args.phone)
    text = str(args.message or "").strip()
    if not phone:
        emit({"success": False, "error": "Invalid destination phone number"}); return 3
    if not text:
        emit({"success": False, "error": "Message is empty"}); return 3
    use_ucs2 = _needs_ucs2(text)
    if len(text) > (70 if use_ucs2 else 160):
        emit({"success": False, "error": "Message is too long for one SMS"}); return 3

    # Fast path: the SIM800 remains at the baud selected in HMI settings.
    ready = False
    try:
        with DirectSoftUart(SAFE_BAUD) as uart:
            ready, _raw = uart.synchronize(attempts=5, timeout_per=0.60)
    except Exception:
        ready = False
    if not ready:
        recovered = _commission_sim800(int(args.baud), startup_wait=0.0, include_sim=True)
        if not recovered.get("success"):
            emit({"success": False, "error": recovered.get("error") or "No SIM800 response", "diagnostic": recovered.get("diagnostic", ""), "backend": BACKEND}); return 3

    try:
        with DirectSoftUart(SAFE_BAUD) as uart:
            ok, raw = uart.synchronize(attempts=6, timeout_per=0.65)
            if not ok:
                raise RuntimeError(f"SIM800 did not answer AT at the configured {SAFE_BAUD} baud")

            prepared = _prepare_sms_runtime(uart)
            if str(prepared.get("sim") or "").upper() != "READY":
                raise RuntimeError("SIM card is not ready" + (f": {prepared.get('sim')}" if prepared.get('sim') else ""))

            # Proven normal path: let SIM800 camp automatically and poll CREG.
            # Signal quality does not gate registration and we do not reset RF.
            network = _wait_for_network_proven(uart, timeout_s=60.0, poll_s=0.8)
            if not network.get("network_ready"):
                stat = network.get("registration", -1)
                if stat == 3:
                    raise RuntimeError("GSM registration denied by operator/SIM")
                raise RuntimeError(f"GSM registration timeout (CREG={stat})")

            # SMSC normally comes from the SIM.  Query it before CMGS so a missing
            # SMSC produces a useful diagnostic instead of a generic FAILED state.
            smsc = ""
            try:
                csca = _response_text(uart.command("AT+CSCA?", 2.5))
                m_smsc = re.search(r'\+CSCA:\s*"([^"]*)"', csca)
                smsc = m_smsc.group(1).strip() if m_smsc else ""
            except Exception:
                csca = ""

            _ensure_sms_text_mode(uart, step='SMS text mode')
            # Prefer the circuit-switched SMS bearer on a 2G SIM800.  Firmware
            # variants that do not implement AT+CGSMS are allowed to ignore it.
            try:
                uart.command("AT+CGSMS=1", 1.6)
            except Exception:
                pass

            if use_ucs2:
                _require_ok(uart.command('AT+CSCS="UCS2"', 2.0), "UCS2 character set")
                _require_ok(uart.command("AT+CSMP=17,167,0,8", 2.0), "UCS2 message parameters")
                dest = _ucs2_hex(phone); payload = _ucs2_hex(text).encode("ascii"); enc = "UCS2"
            else:
                _require_ok(uart.command('AT+CSCS="GSM"', 2.0), "GSM character set")
                _require_ok(uart.command("AT+CSMP=17,167,0,0", 2.0), "GSM message parameters")
                dest = phone; payload = text.encode("ascii"); enc = "GSM"

            prompt, _prompt_meta = uart.exchange(
                f'AT+CMGS="{dest}"\r'.encode("ascii"), 12.0,
                markers=(b'>', b'ERROR', b'+CMS ERROR:', b'+CME ERROR:'), quiet_after=0.18,
            )
            ptxt = _response_text(prompt)
            if ">" not in ptxt or _response_has_error(prompt):
                cms = _cms_error_message(ptxt)
                detail = cms or _compact(ptxt)
                raise RuntimeError("SIM800 did not accept SMS destination" + (f": {detail}" if detail else ""))

            # After Ctrl-Z the network can legitimately take many seconds. Never
            # retry this stage automatically because that could create duplicates.
            response, _send_meta = uart.exchange(
                payload + b"\x1a", 55.0,
                markers=(b"+CMGS:", b"+CMS ERROR:", b"+CME ERROR:", b"ERROR"), quiet_after=0.45,
            )
            rtxt = _response_text(response)
            if "+CMGS:" in rtxt and not _response_ok(response):
                more = uart.read_until((b"\r\nOK\r\n", b"\r\n0\r\n", b"ERROR", b"+CMS ERROR:"), 12.0)
                response += more; rtxt += _response_text(more)
            # +CMGS alone is NOT successful submission: require final OK too.
            if "+CMGS:" not in rtxt or not _response_ok(response) or _response_has_error(response):
                cms = _cms_error_message(rtxt)
                detail = cms or _compact(rtxt)
                if not smsc and ("330" in rtxt or not detail):
                    detail = (detail + "; " if detail else "") + "SMSC address is empty/unknown on the SIM"
                raise RuntimeError("SMS send failed" + (f": {detail}" if detail else ""))

            mm = re.search(r"\+CMGS:\s*(\d+)", rtxt)
            emit({
                "success": True, "phone": phone, "encoding": enc, "baud": SAFE_BAUD,
                "message_ref": mm.group(1) if mm else "", "response": rtxt[-500:], "backend": BACKEND,
                "network": network.get("network"), "registration": network.get("registration"),
                "packet_registration": network.get("packet_registration", -1),
                "registration_source": network.get("registration_source", ""),
                "registration_confirmed": network.get("registration_confirmed", False),
                "signal_percent": network.get("signal_percent"), "operator": network.get("operator", ""),
                "smsc": smsc,
            })
            return 0
    except Exception as exc:
        emit({"success": False, "error": str(exc), "backend": BACKEND, "baud": SAFE_BAUD}); return 3




@contextmanager
def _fast_outbound_uart(requested_baud: int):
    """Keep AT synchronization and CMGS in one exclusive GPIO session.

    Old behavior opened GPIO, synchronized, closed it, reopened GPIO, and
    synchronized AGAIN for every batch. A status poll could seize the lock
    between those sessions and delay urgent alarms by many seconds.
    Commissioning is reserved for a proven AT failure, not for a busy GPIO
    owner or an actual send-stage exception.
    """
    with ExitStack() as stack:
        uart = stack.enter_context(DirectSoftUart(SAFE_BAUD))
        ready, _ = uart.synchronize(attempts=5, timeout_per=0.60)
        if not ready:
            stack.close()  # Never commission while holding the GPIO lock.
            recovered = _commission_sim800(requested_baud, startup_wait=0.0, include_sim=True)
            if not recovered.get('success'):
                raise RuntimeError(recovered.get('error') or 'SIM800 AT link unavailable')
            uart = stack.enter_context(DirectSoftUart(SAFE_BAUD))
            ready, _ = uart.synchronize(attempts=5, timeout_per=0.60)
            if not ready:
                raise RuntimeError('SIM800 did not answer AT after baud recovery')
        yield uart


def do_send_batch(args) -> int:
    """One PIC-independent SIM800 GPIO session for up to four recipients.

    Each CMGS is independent and never retried after an ambiguous response.
    The caller receives one outcome per phone even after errors on other phones.
    """
    try:
        requested = json.loads(args.phones_json)
    except (ValueError, TypeError):
        emit({"success": False, "error": "Invalid recipients JSON"}); return 3
    if not isinstance(requested, list) or not 1 <= len(requested) <= 4:
        emit({"success": False, "error": "Provide 1-4 recipients"}); return 3
    phones = [_normalize_phone(x) for x in requested]
    if any(not phone for phone in phones) or len(set(phones)) != len(phones):
        emit({"success": False, "error": "Invalid or duplicated phone number"}); return 3
    message = str(args.message or '').strip()
    use_ucs2 = _needs_ucs2(message)
    if not message or len(message) > (70 if use_ucs2 else 160):
        emit({"success": False, "error": "SMS text is empty or exceeds single-message limit"}); return 3
    results = []
    batch_start = time.monotonic()
    preparation_seconds = None
    try:
        with _fast_outbound_uart(int(args.baud)) as uart:
            prepared = _prepare_outbound_sms_fast(uart)
            if str(prepared.get('sim') or '').upper() != 'READY':
                raise RuntimeError('SIM is not READY')
            # Signal strength does not prove SMS service. Avoid an additional
            # 10-second CREG/CGREG/COPS preflight for EVERY alarm batch; CMGS
            # is the authoritative submission attempt. Never block on operator
            # selection, or reset the modem, when sending an urgent alert.
            if use_ucs2:
                _require_ok(uart.command('AT+CSCS="UCS2"', 2.0), 'UCS2 charset')
                _require_ok(uart.command('AT+CSMP=17,167,0,8', 2.0), 'UCS2 parameters')
                payload = _ucs2_hex(message).encode('ascii')
            else:
                _require_ok(uart.command('AT+CSCS="GSM"', 2.0), 'GSM charset')
                _require_ok(uart.command('AT+CSMP=17,167,0,0', 2.0), 'GSM parameters')
                payload = message.encode('ascii')
            preparation_seconds = round(time.monotonic() - batch_start, 2)
            for phone in phones:
                recipient_start = time.monotonic()
                result = {'phone': phone, 'success': False, 'message_ref': '', 'retry_safe': True, 'stage': 'before_cmgs', 'preparation_s': preparation_seconds}
                try:
                    destination = _ucs2_hex(phone) if use_ucs2 else phone
                    prompt, _ = uart.exchange(
                        f'AT+CMGS="{destination}"\r'.encode('ascii'), 12.0,
                        markers=(b'>', b'ERROR', b'+CMS ERROR:', b'+CME ERROR:'), quiet_after=0.18,
                    )
                    if b'>' not in prompt or _response_has_error(prompt):
                        raise RuntimeError('SMS destination rejected: ' + _compact(_response_text(prompt)))
                    result['prompt_elapsed_s'] = round(time.monotonic() - recipient_start, 2)
                    # Once Ctrl-Z is sent, a timeout is ambiguous. Never retry
                    # automatically: SMS may already be accepted by the network.
                    result['retry_safe'] = False
                    result['stage'] = 'awaiting_cmgs'
                    response, _ = uart.exchange(
                        payload + b'\x1a', 55.0,
                        markers=(b'+CMGS:', b'+CMS ERROR:', b'+CME ERROR:', b'ERROR'), quiet_after=0.45,
                    )
                    if b'+CMGS:' in response and not _response_ok(response):
                        response += uart.read_until((b'\r\nOK\r\n', b'\r\n0\r\n', b'ERROR', b'+CMS ERROR:'), 12.0)
                    result['submit_elapsed_s'] = round(time.monotonic() - recipient_start - result['prompt_elapsed_s'], 2)
                    txt = _response_text(response)
                    if '+CMGS:' not in txt or not _response_ok(response) or _response_has_error(response):
                        raise RuntimeError('SMS send failed: ' + (_cms_error_message(txt) or _compact(txt)))
                    match = re.search(r'\+CMGS:\s*(\d+)', txt)
                    result.update(success=True, message_ref=(match.group(1) if match else ''), stage='submitted')
                except Exception as exc:
                    result['error'] = str(exc)[:250]
                result['elapsed_s'] = round(time.monotonic() - recipient_start, 2)
                results.append(result)
                # Durable receipt can be recorded by HMI as soon as this phone
                # has a verified CMGS result; do not wait for slow later phones.
                emit({'event': 'sms_recipient_result', 'result': result})
                # SIM800 CMGS replies are processed sequentially, never in parallel.
                # GPIO remains locked until all recipients were attempted.
                if len(results) < len(phones):
                    time.sleep(0.35)  # Preserve proven modem command spacing; no trailing sleep.
    except Exception as exc:
        # Link/network failure affects every remaining receiver, but is recorded
        # individually so the second, third and fourth number are not forgotten.
        for phone in phones[len(results):]:
            results.append({'phone': phone, 'success': False, 'error': str(exc)[:250], 'retry_safe': True, 'stage': 'before_cmgs'})
    emit({'success': all(row['success'] for row in results), 'results': results,
          'preparation_s': preparation_seconds,
          'elapsed_s': round(time.monotonic() - batch_start, 2), 'backend': BACKEND})
    return 0 if all(row['success'] for row in results) else 3


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="action", required=True)
    for name in ("preflight", "loopback", "probe", "prepare", "attach", "status", "at-test"):
        p = sub.add_parser(name); p.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    s = sub.add_parser("send"); s.add_argument("--baud", type=int, default=DEFAULT_BAUD); s.add_argument("--phone", required=True); s.add_argument("--message", required=True)
    b = sub.add_parser("send-batch")
    b.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    b.add_argument("--phones-json", required=True)
    b.add_argument("--message", required=True)
    args = ap.parse_args()
    global SAFE_BAUD
    if int(args.baud) not in OFFICIAL_BAUDS:
        emit({"success": False, "error": f"Unsupported SIM800 baud: {args.baud}"})
        return 2
    SAFE_BAUD = int(args.baud)
    try:
        if args.action == "preflight": return do_preflight(args)
        if args.action == "loopback": return do_loopback(args)
        if args.action == "probe": return do_probe(args)
        if args.action == "prepare": return do_prepare(args)
        if args.action == "attach": return do_attach(args)
        if args.action == "status": return do_status(args)
        if args.action == "at-test": return do_at(args)
        if args.action == "send-batch": return do_send_batch(args)
        return do_send(args)
    except Exception as exc:
        emit({"success": False, "error": str(exc), "backend": BACKEND}); return 9

if __name__ == "__main__":
    raise SystemExit(main())
