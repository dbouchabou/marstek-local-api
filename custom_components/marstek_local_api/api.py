"""Marstek Local API UDP client.

Architecture: each MarstekUDPClient owns its own ephemeral UDP socket.
There is no shared state across clients. This eliminates the race conditions
inherent in shared-transport designs and simplifies dispatch: each socket
receives only datagrams meant for its single owner.

Commands are serialized per client via ``asyncio.Lock`` so only one command
is in flight at a time toward a given battery. ``request_delay`` enforces a
minimum quiet window between two consecutive commands, which the Marstek
firmware needs to avoid starving its CT/EM channel. Inside a command's wait
window the same frame is sent again every RESEND_INTERVAL seconds until the
first answer; a battery never gets two frames within RESEND_INTERVAL.

A simple circuit breaker tracks consecutive failures and exposes
``is_available``. The coordinator can use this to skip polling cycles for a
battery that is repeatedly timing out, instead of continuing to hammer it.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import random
import socket
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

import psutil

from .const import (
    ALL_API_METHODS,
    COMMAND_BACKOFF_BASE,
    COMMAND_BACKOFF_FACTOR,
    COMMAND_BACKOFF_JITTER,
    COMMAND_BACKOFF_MAX,
    COMMAND_MAX_ATTEMPTS,
    COMMAND_TIMEOUT,
    DEFAULT_MAX_FAILURES,
    WRITE_COMMAND_GIVE_UP,
    WRITE_COMMAND_MAX_ATTEMPTS,
    WRITE_COMMAND_TIMEOUT,
    DEFAULT_PORT,
    DEFAULT_REQUEST_DELAY,
    DISCOVERY_BROADCAST_INTERVAL,
    DISCOVERY_TIMEOUT,
    ERROR_METHOD_NOT_FOUND,
    MAX_MSG_ID,
    METHOD_BATTERY_STATUS,
    METHOD_BLE_STATUS,
    METHOD_EM_STATUS,
    METHOD_ES_MODE,
    METHOD_ES_SET_MODE,
    METHOD_ES_STATUS,
    METHOD_GET_DEVICE,
    METHOD_PV_STATUS,
    METHOD_WIFI_STATUS,
    RESEND_INTERVAL,
    RESEND_INTERVAL_DEGRADED,
)

_LOGGER = logging.getLogger(__name__)

# Message ids of the last commands, kept to recognise their late duplicates.
_RECENT_IDS = 32

# Time of the last frame sent to each battery address, shared by every client
# of this module: a client created by a reload keeps the 2 s gap after the
# last frame of the client it replaces. Bounded (oldest addresses dropped).
_LAST_FRAME_AT: OrderedDict[str, float] = OrderedDict()
_LAST_FRAME_HOSTS = 64


def _now() -> float:
    """Monotonic time of the event loop (replaced by tests: simulated time)."""
    return asyncio.get_running_loop().time()


async def _sleep(seconds: float) -> None:
    """Wait (replaced by tests: simulated time)."""
    await asyncio.sleep(seconds)


async def _wait(event: asyncio.Event, timeout: float) -> bool:
    """Wait at most ``timeout`` seconds for ``event``; True when it is set."""
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except TimeoutError:
        return False
    return True


def _empty_command_stats() -> dict[str, Any]:
    """Statistics of a command never attempted."""
    return {
        "total_attempts": 0,
        "total_success": 0,
        "total_timeouts": 0,
        "total_failures": 0,
        "last_success": None,
        "last_attempt": None,
        "last_latency": None,
        "last_timeout": False,
        "last_error": None,
        "last_error_code": None,
        "last_updated": None,
        "last_success_at": None,
        "last_success_payload": None,
        "unsupported_error_count": 0,
        "supported": None,
        # Frames sent again inside a window, answers received more than once.
        "total_resends": 0,
        "last_resends": None,
        "duplicate_responses": 0,
        # First answer received after the command had failed (no answer in time).
        "late_responses": 0,
    }


def _error_of(message: dict) -> dict[str, Any] | None:
    """JSON-RPC error of an answer, whatever its type; None without error."""
    error = message.get("error")
    if error is None or isinstance(error, dict):
        return error
    return {"message": str(error)}


def _is_answer(message: dict) -> bool:
    """True for a usable answer: an error, or a result of the expected type."""
    return _error_of(message) is not None or isinstance(message.get("result"), dict)


@dataclass(eq=False)
class _Exchange:
    """One command: its frame, sent as often as needed, and its answer."""

    method: str
    msg_id: int
    payload: str
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    answer: dict[str, Any] = field(default_factory=dict)
    first_sent: float | None = None
    frames: int = 0
    window_frames: int = 0

    @property
    def resends(self) -> int:
        """Frames sent again in the current window."""
        return max(0, self.window_frames - 1)

    def receive(self, message: dict, _addr: Any) -> None:
        """Handler of the received messages.

        Other ids (late answers to earlier commands) and duplicates of this
        one are ignored (_track_answer counts duplicates), and so are unusable
        answers: the frame is sent again.
        """
        if message.get("id") == self.msg_id and not self.answered.is_set() and _is_answer(message):
            self.answer = message
            self.answered.set()


def _sender_address(host: str | None) -> str | None:
    """Address the answers of ``host`` come from, None when unknown.

    Datagram sources are dotted IPv4 strings: a configured IP is normalised
    (spaces, IPv4-mapped IPv6), and a host name gives no filter rather than
    dropping every answer of its battery.
    """
    if not host:
        return None
    try:
        address = ipaddress.ip_address(host.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


class MarstekUDPClient:
    """Per-battery UDP client.

    Each instance owns its own ephemeral UDP socket. There is no socket
    sharing between clients — this is the key architectural difference from
    the legacy "shared transport per port" approach. Benefits:

    * No race conditions on global mutable state.
    * Each socket talks to one host; datagrams from any other address are
      ignored (see ``_handle_message``).
    * No dispatch loop to N clients.
    * Discovery doesn't need to pause active clients (separate socket).
    * Firmware fault on one battery doesn't perturb the others' sockets.

    Commands are serialized via ``self._command_lock``. ``request_delay``
    enforces a minimum quiet window between consecutive commands. A circuit
    breaker (``failures_before_unavailable``) marks the client unavailable
    after N consecutive failures so the coordinator can stop hammering a
    struggling battery.
    """

    def __init__(
        self,
        hass,
        host: str | None = None,
        remote_port: int = DEFAULT_PORT,
        request_delay: float = DEFAULT_REQUEST_DELAY,
        failures_before_unavailable: int = DEFAULT_MAX_FAILURES,
    ) -> None:
        """Initialize the UDP client.

        Args:
            hass: Home Assistant instance (unused but kept for compat).
            host: Target host IP. None means this client is for broadcast/
                discovery only and won't be sent unicast commands.
            remote_port: Remote port to send to (defaults to DEFAULT_PORT).
            request_delay: Minimum seconds between two consecutive commands
                toward this battery. 0.0 disables the wait (commands still
                serialized by the lock).
            failures_before_unavailable: Consecutive failures before the
                circuit breaker trips and ``is_available`` returns False.
                0 disables the circuit breaker.
        """
        self.hass = hass
        self.host = host
        self._sender = _sender_address(host)
        self.remote_port = remote_port
        self.transport: asyncio.DatagramTransport | None = None
        self.protocol: MarstekProtocol | None = None
        self._connected = False
        # Set for good by disconnect(): a closed client never reopens a
        # socket (a reload creates new clients).
        self._closed = False
        self._command_stats: dict[str, dict[str, Any]] = {}
        self._msg_id_counter = 0
        # id -> [method, answered, finished, params] of the last commands.
        self._recent_ids: OrderedDict[int, list] = OrderedDict()
        # Called when ES.SetMode is answered after it failed (mode applied
        # although the caller was told "no answer").
        # Receives the mode configuration of that ES.SetMode and whether the
        # battery applied it (False: refused).
        self.on_late_set_mode: Callable[[dict, bool], None] | None = None

        # Per-client temporary handlers (used by send_command response wait
        # and by discover_devices). With per-entry sockets and the command
        # lock, there's at most one wait-handler active at a time per client.
        self._handlers: list = []

        # Serialization
        self._command_lock = asyncio.Lock()
        self._last_command_at: float | None = None  # end of the last command
        self.request_delay = max(0.0, request_delay)

        # Circuit breaker (3-state: closed / open / half-open).
        # The breaker trips after ``failures_before_unavailable`` consecutive
        # failures. After tripping, ``is_available`` returns False to let
        # the coordinator skip polling cycles. Every ``_probe_interval``
        # seconds we transition to "half-open" and allow exactly one probe
        # command. If the probe succeeds, the breaker closes and normal
        # polling resumes. If it fails, we stay open for another interval.
        # Without this half-open logic, the breaker would latch open forever
        # — _consecutive_failures only resets inside send_command, which the
        # coordinator stops calling once is_available becomes False.
        self.failures_before_unavailable = max(0, failures_before_unavailable)
        self._consecutive_failures = 0
        self._tripped_at: float | None = None
        # Counted from the end of the failed probe: shorter than a 60 s scan
        # interval, or one due time out of two would be skipped.
        self._probe_interval: float = 45.0

    @property
    def is_available(self) -> bool:
        """Return False when the circuit breaker is fully open.

        Three states:
            * closed: ``_consecutive_failures < threshold`` → True (normal)
            * open: tripped recently → False (coordinator should skip)
            * half-open: tripped but ``_probe_interval`` elapsed → True
              (coordinator is invited to send one probe; if it fails the
              breaker re-opens, if it succeeds the breaker closes)

        The coordinator should still call ``send_command`` even when this
        returns True after recovery — that's the whole point of the probe.
        Without the half-open transition, the breaker would latch open
        forever because ``_consecutive_failures`` only resets inside a
        successful ``send_command`` that the coordinator stops issuing.
        """
        if self.failures_before_unavailable <= 0:
            return True  # Circuit breaker disabled
        if self._consecutive_failures < self.failures_before_unavailable:
            return True  # Closed state — normal operation
        # Tripped. Check if it's time for a recovery probe.
        if self._tripped_at is None:
            # Defensive: shouldn't happen, but if it does, allow a probe.
            return True
        try:
            elapsed = _now() - self._tripped_at
        except RuntimeError:
            # No running loop (e.g. introspection from sync context); be
            # conservative and report unavailable.
            return False
        return elapsed >= self._probe_interval

    @property
    def breaker_tripped(self) -> bool:
        """True while the breaker is open or half-open (battery not answering)."""
        return 0 < self.failures_before_unavailable <= self._consecutive_failures

    @property
    def breaker_state(self) -> str:
        """closed (normal), open (battery skipped) or half_open (probe allowed)."""
        if not self.breaker_tripped:
            return "closed"
        return "half_open" if self.is_available else "open"

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive failures since the last answered command."""
        return self._consecutive_failures

    def _on_command_answered(self) -> None:
        """Update breaker state after an answered command (a result or an error).

        Closes the breaker: clears the failure counter and the trip timestamp.
        This is the "half-open → closed" transition when called after a probe
        succeeded, and a no-op (already reset) in normal closed state.
        """
        was_tripped = self._tripped_at is not None
        self._consecutive_failures = 0
        self._tripped_at = None
        if was_tripped:
            _LOGGER.info(
                "Circuit breaker closed: %s recovered after probe", self.host,
            )

    def _on_command_failure(self, method: str) -> None:
        """Update breaker state after a failed command.

        Increments the failure counter. If the threshold is reached for the
        first time, records ``_tripped_at`` to start the probe-interval timer.
        If we were in half-open (already tripped) and this is a failed probe,
        we reset ``_tripped_at`` to "now" so the next probe waits another full
        interval — avoiding hammering a still-broken battery. A failed mode
        change does not postpone the probe: repeated orders would block it.
        """
        if self.failures_before_unavailable <= 0:
            return  # Breaker disabled, nothing to track
        self._consecutive_failures += 1
        try:
            now = _now()
        except RuntimeError:
            now = time.monotonic()
        if self._consecutive_failures >= self.failures_before_unavailable:
            if self._tripped_at is None:
                _LOGGER.warning(
                    "Circuit breaker opened: %s reached %d consecutive failures; "
                    "skipping polling cycles, next probe in %.0fs",
                    self.host, self._consecutive_failures, self._probe_interval,
                )
            else:
                _LOGGER.debug(
                    "Probe failed for %s (%d total failures), retrying in %.0fs",
                    self.host, self._consecutive_failures, self._probe_interval,
                )
                if method == METHOD_ES_SET_MODE:
                    return
            self._tripped_at = now

    async def connect(self) -> None:
        """Open a fresh ephemeral UDP socket dedicated to this client."""
        self._raise_if_closed()
        if self._connected and self.transport:
            return

        _LOGGER.info(
            "Opening UDP socket: host=%s remote_port=%s request_delay=%.2fs",
            self.host or "broadcast", self.remote_port, self.request_delay,
        )

        loop = asyncio.get_running_loop()
        try:
            # local_addr=("0.0.0.0", 0): bind on all interfaces, ephemeral
            # port. allow_broadcast=True so the same socket can also do
            # discovery if needed.
            self.transport, self.protocol = await loop.create_datagram_endpoint(
                lambda: MarstekProtocol(self),
                local_addr=("0.0.0.0", 0),
                allow_broadcast=True,
            )
            if self._closed:  # disconnect() ran while the socket was opening
                self.transport.close()
                self.transport = None
                self.protocol = None
                self._raise_if_closed()
            self._connected = True
            sock = self.transport.get_extra_info("socket")
            local = sock.getsockname() if sock else "unknown"
            _LOGGER.info(
                "UDP socket open: local=%s target=%s:%s",
                local, self.host or "broadcast", self.remote_port,
            )
        except Exception as err:
            _LOGGER.error(
                "Failed to open UDP socket for host=%s: %s",
                self.host, err, exc_info=True,
            )
            raise

    def _on_connection_lost(self, protocol: MarstekProtocol, exc: Exception | None) -> None:
        """Forget a closed socket so the next command opens a new one."""
        if protocol is not self.protocol:
            return  # an older socket, already replaced
        if exc is not None:
            _LOGGER.warning("UDP socket for %s lost: %s", self.host or "broadcast", exc)
        self.transport = None
        self.protocol = None
        self._connected = False

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise MarstekClientClosed(f"UDP client for {self.host or 'broadcast'} is closed")

    async def disconnect(self) -> None:
        """Close this client's UDP socket for good (no reopening)."""
        self._closed = True
        if not self._connected:
            return
        if self.transport:
            try:
                self.transport.close()
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Error closing transport for %s: %s", self.host, err)
        self.transport = None
        self.protocol = None
        self._connected = False
        _LOGGER.debug("UDP socket closed for host=%s", self.host or "broadcast")

    def register_handler(self, handler) -> None:
        """Register an incoming-message handler."""
        if handler not in self._handlers:
            self._handlers.append(handler)

    def unregister_handler(self, handler) -> None:
        """Unregister an incoming-message handler."""
        if handler in self._handlers:
            self._handlers.remove(handler)

    async def _handle_message(self, data: bytes, addr: tuple) -> None:
        """Dispatch a received datagram to the client's local handlers.

        A client bound to a battery ignores datagrams from any other address
        (another battery's broadcast answer, stray traffic). Discovery
        clients (host None) accept every sender.
        """
        if self._sender and addr[0] != self._sender:
            _LOGGER.debug(
                "Ignoring datagram from %s:%s (client for %s)", addr[0], addr[1], self.host,
            )
            return
        try:
            message = json.loads(data.decode())
        except (ValueError, RecursionError) as err:  # invalid UTF-8 or JSON
            _LOGGER.error(
                "Unreadable datagram from %s: %s (data=%r)", addr, err, data[:200],
            )
            return
        _LOGGER.debug(
            "Recv from %s:%s (%d bytes): %s", addr[0], addr[1], len(data), message,
        )
        if not isinstance(message, dict) or type(message.get("id")) is not int:
            _LOGGER.debug("Ignoring datagram without message id from %s", addr[0])
            return
        self._track_answer(message)
        # Snapshot to allow safe (un)register during dispatch.
        for handler in list(self._handlers):
            try:
                result = handler(message, addr)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.error("Handler error: %s", err, exc_info=True)

    def _track_answer(self, message: dict) -> None:
        """Count duplicate answers and late ones (after the command failed).

        Covers resent frames answered twice and answers arriving after the
        command ended, during the next one (its handler ignores other ids).
        A late answer to ES.SetMode is logged and the owner is told whether
        the battery applied the mode (caller told "did not answer") or
        refused it (``set_result`` false or an error).
        """
        entry = self._recent_ids.get(message.get("id"))
        if entry is None or not _is_answer(message):
            return
        method, answered, finished, params = entry
        if answered:
            self._stats(method)["duplicate_responses"] += 1
            return
        entry[1] = True
        if not finished:
            return
        self._stats(method)["late_responses"] += 1
        if method == METHOD_ES_SET_MODE:
            applied = _error_of(message) is None and bool(message["result"].get("set_result"))
            _LOGGER.info(
                "Late %s to %s from %s after the command failed: the battery %s the mode",
                "answer" if applied else "refusal", method, self.host,
                "applied" if applied else "refused",
            )
            if self.on_late_set_mode is not None:
                self.on_late_set_mode(params.get("config") or {}, applied)

    def _remember_id(self, msg_id: int, method: str, params: dict) -> list:
        """Keep the id of a command to recognise its duplicate and late answers."""
        self._recent_ids.pop(msg_id, None)
        entry = self._recent_ids[msg_id] = [method, False, False, params]
        while len(self._recent_ids) > _RECENT_IDS:
            self._recent_ids.popitem(last=False)
        return entry

    def _note_frame(self) -> float:
        """Remember the time of a frame sent to this battery (all clients)."""
        sent_at = _now()
        if self.host:
            _LAST_FRAME_AT.pop(self.host, None)
            _LAST_FRAME_AT[self.host] = sent_at
            while len(_LAST_FRAME_AT) > _LAST_FRAME_HOSTS:
                _LAST_FRAME_AT.popitem(last=False)
        return sent_at

    async def _pace(self, method: str) -> None:
        """Wait before the first frame of a command.

        ``request_delay`` after the end of the previous command, and never
        less than RESEND_INTERVAL after the previous frame: a battery never
        gets two frames within 2 s (a mode change right after a read).
        """
        now = _now()
        wait = 0.0
        if self.request_delay > 0 and self._last_command_at is not None:
            wait = self.request_delay - (now - self._last_command_at)
        last_frame = _LAST_FRAME_AT.get(self.host) if self.host else None
        if last_frame is not None:
            wait = max(wait, RESEND_INTERVAL - (now - last_frame))
        if wait > 0:
            _LOGGER.debug(
                "Pacing %s: waiting %.2fs (request_delay=%.2fs host=%s)",
                method, wait, self.request_delay, self.host,
            )
            await _sleep(wait)

    async def send_command(
        self,
        method: str,
        params: dict | None = None,
        timeout: float | None = None,
        max_attempts: int | None = None,
        resend_interval: float | None = None,
        give_up_after: float | None = None,
    ) -> dict | None:
        """Send a JSON-RPC command and wait for the matching response.

        Serialized via the client's lock — only one command in flight per
        battery at a time. ``timeout``: length of one window; ``max_attempts``:
        number of windows. ``give_up_after``: seconds from this call after
        which nothing more is sent, waiting for the lock included. Honors
        ``request_delay`` and RESEND_INTERVAL for pacing. Updates the circuit
        breaker counters.
        """
        # Fail fast, without waiting for the lock or opening a socket, once
        # the entry is unloaded (pending read-back, late poll).
        self._raise_if_closed()
        if params is None:
            params = {"id": 0}

        window = timeout if timeout is not None else COMMAND_TIMEOUT
        attempt_limit = max_attempts if max_attempts is not None else COMMAND_MAX_ATTEMPTS

        give_up_at = float("inf") if give_up_after is None else _now() + give_up_after

        async with self._command_lock:
            # Under the lock: after a lost socket, concurrent commands (poll,
            # mode change, read-back) must not each open one.
            if not self._connected:
                await self.connect()
            await self._pace(method)
            if _now() >= give_up_at:  # nothing sent: not a battery failure
                raise MarstekAPIError(
                    f"{method} not sent to {self.host}: busy for {give_up_after:.0f} s"
                )

            try:
                result = await self._send_command_locked(
                    method, params, window, attempt_limit, resend_interval, give_up_at,
                )
                if result is not None:
                    self._on_command_answered()
                else:
                    self._on_command_failure(method)
                return result
            except MarstekResponseError:  # an error answer: the battery answers
                self._on_command_answered()
                raise
            except Exception:
                if not self._closed:  # unloaded meanwhile: not a battery failure
                    self._on_command_failure(method)
                raise
            finally:
                self._last_command_at = _now()

    async def _send_command_locked(
        self,
        method: str,
        params: dict,
        window: float,
        attempt_limit: int,
        resend_interval: float | None = None,
        give_up_at: float = float("inf"),
    ) -> dict | None:
        """Windows of resends of one frame. Must be called with the lock held.

        Every frame of the command carries the same message id: the first
        answer to any of them ends the command, later ones are duplicates.
        """
        # 16-bit message ID wrap (Venus E V139+ firmware treats IDs as 16-bit).
        # IDs run from 1 to 65535: 0 is the discovery ID.
        self._msg_id_counter = self._msg_id_counter % (MAX_MSG_ID - 1) + 1
        msg_id = self._msg_id_counter
        exchange = _Exchange(
            method, msg_id, json.dumps({"id": msg_id, "method": method, "params": params})
        )
        recent = self._remember_id(msg_id, method, params)
        last_exception: Exception | None = None

        await asyncio.sleep(0)  # Let event loop drain pending datagrams

        self.register_handler(exchange.receive)
        try:
            for attempt in range(1, attempt_limit + 1):
                if _now() >= give_up_at and not exchange.answered.is_set():
                    break
                label = f"window {attempt}/{attempt_limit}"
                try:
                    await self._send_window(
                        exchange, min(_now() + window, give_up_at),
                        resend_interval or RESEND_INTERVAL, label,
                    )
                    return self._result_of(exchange, attempt)
                except TimeoutError:
                    self._record_command_result(
                        method, success=False, attempt=attempt,
                        latency=None, timeout=True, error="timeout",
                        resends=exchange.resends,
                    )
                    # Lost datagrams are frequent on Wi-Fi: only the final
                    # failure is logged above debug level.
                    _LOGGER.debug(
                        "%s timed out after %ss (%s, %d frame(s), host=%s)",
                        method, window, label, exchange.frames, self.host,
                    )
                    last_exception = None
                except MarstekAPIError:
                    raise
                except Exception as err:
                    self._record_command_result(
                        method, success=False, attempt=attempt,
                        latency=None, timeout=False, error=str(err),
                        resends=exchange.resends,
                    )
                    _LOGGER.error(
                        "Error sending %s to %s in %s: %s",
                        method, self.host, label, err, exc_info=True,
                    )
                    last_exception = err

                if attempt < attempt_limit:
                    delay = self._compute_backoff_delay(attempt)
                    _LOGGER.debug(
                        "Backoff %.2fs before window %d/%d of %s",
                        delay, attempt + 1, attempt_limit, method,
                    )
                    await _sleep(delay)
        finally:
            self.unregister_handler(exchange.receive)
            recent[2] = True  # later answers are late (or duplicates)

        if last_exception:
            raise last_exception

        _LOGGER.info(
            "%s to %s failed after %d window(s); no result",
            method, self.host, attempt_limit,
        )
        return None

    async def _send_window(
        self, exchange: _Exchange, deadline: float, resend_interval: float, label: str
    ) -> None:
        """Send the frame, again every ``resend_interval``, until answered.

        TimeoutError at the deadline.
        """
        exchange.window_frames = 0
        while not exchange.answered.is_set():  # maybe since the previous window
            self._raise_if_closed()  # unloaded during the wait
            _LOGGER.debug(
                "Send (%s, frame %d) → %s:%s: %s",
                label, exchange.frames + 1, self.host, self.remote_port, exchange.payload,
            )
            await self._send_to_host(exchange.payload)
            sent_at = self._note_frame()
            if exchange.first_sent is None:
                exchange.first_sent = sent_at
            exchange.frames += 1
            exchange.window_frames += 1
            answered = await _wait(
                exchange.answered, min(resend_interval, deadline - _now())
            )
            if not answered and _now() >= deadline and not exchange.answered.is_set():
                raise TimeoutError

    def _result_of(self, exchange: _Exchange, attempt: int) -> dict:
        """Result of an answered exchange, MarstekResponseError if it is an error."""
        if (error := _error_of(exchange.answer)) is not None:
            error_code = error.get("code")
            error_msg = error.get("message")
            self._record_command_result(
                exchange.method, success=False, attempt=attempt,
                latency=None, timeout=False,
                error=error_msg, error_code=error_code, resends=exchange.resends,
            )
            raise MarstekResponseError(f"API error {error_code}: {error_msg}")

        latency = _now() - exchange.first_sent
        self._record_command_result(
            exchange.method, success=True, attempt=attempt,
            latency=latency, timeout=False, error=None,
            error_code=None, response=exchange.answer, resends=exchange.resends,
        )
        _LOGGER.debug(
            "%s ok in %.2fs (window %d, %d frame(s))",
            exchange.method, latency, attempt, exchange.frames,
        )
        return exchange.answer["result"]

    async def _send_to_host(self, message: str) -> None:
        """Send a unicast (or broadcast if host is None) datagram."""
        if not self.transport:
            raise MarstekAPIError("Not connected")
        if self.host:
            self.transport.sendto(message.encode(), (self.host, self.remote_port))
        else:
            await self.broadcast(message)

    def _compute_backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter."""
        base_delay = COMMAND_BACKOFF_BASE * (COMMAND_BACKOFF_FACTOR ** (attempt - 1))
        capped = min(base_delay, COMMAND_BACKOFF_MAX)
        if COMMAND_BACKOFF_JITTER > 0:
            return capped + random.uniform(0, COMMAND_BACKOFF_JITTER)
        return capped

    def _record_command_result(
        self,
        method: str,
        *,
        success: bool,
        attempt: int,
        latency: float | None,
        timeout: bool,
        error: str | None,
        error_code: int | None = None,
        response: dict[str, Any] | None = None,
        resends: int = 0,
    ) -> None:
        """Track command statistics for diagnostics (one call per window).

        ``latency``: from the first frame of the command to the answer.
        ``resends``: frames sent again in this window.
        """
        stats = self._stats(method)
        stats["total_attempts"] += 1
        stats["total_resends"] += resends
        stats["last_resends"] = resends
        if success:
            stats["total_success"] += 1
            stats["supported"] = True
        elif timeout:
            stats["total_timeouts"] += 1
        else:
            stats["total_failures"] += 1
        stats["last_success"] = success
        stats["last_attempt"] = attempt
        stats["last_latency"] = latency
        stats["last_timeout"] = timeout
        stats["last_error"] = error
        stats["last_error_code"] = error_code
        stats["last_updated"] = time.time()
        if success:
            stats["last_success_at"] = stats["last_updated"]
            # Only the result: the envelope's "src" names the sender, MAC included.
            result = (response or {}).get("result")
            stats["last_success_payload"] = deepcopy(result) if result is not None else None
        if error_code == ERROR_METHOD_NOT_FOUND:
            stats["unsupported_error_count"] = stats.get("unsupported_error_count", 0) + 1
            if stats["unsupported_error_count"] >= 2:
                stats["supported"] = False

    def _stats(self, method: str) -> dict[str, Any]:
        return self._command_stats.setdefault(method, _empty_command_stats())

    def get_command_stats(self, method: str) -> dict[str, Any] | None:
        """Return snapshot of command statistics for one method."""
        stats = self._command_stats.get(method)
        return dict(stats) if stats is not None else None

    def get_all_command_stats(self) -> dict[str, dict[str, Any]]:
        """Return snapshot of all command statistics (including never-attempted)."""
        return {
            method: dict(self._command_stats.get(method) or _empty_command_stats())
            for method in ALL_API_METHODS
        }

    async def broadcast(self, message: str) -> None:
        """Broadcast a message on all detected interfaces."""
        if not self.transport:
            await self.connect()
        for broadcast_addr in self._get_broadcast_addresses():
            try:
                self.transport.sendto(message.encode(), (broadcast_addr, self.remote_port))
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.debug("Broadcast to %s failed: %s", broadcast_addr, err)
        _LOGGER.debug("Broadcast sent: %s", message)

    def _get_broadcast_addresses(self) -> list[str]:
        """Return broadcast addresses for non-loopback IPv4 interfaces."""
        broadcast_addrs: set[str] = set()
        try:
            for _iface, addrs in psutil.net_if_addrs().items():
                for addr in addrs:
                    if addr.family != socket.AF_INET:
                        continue
                    if addr.address.startswith("127."):
                        continue
                    if not addr.broadcast:
                        continue
                    broadcast_addrs.add(addr.broadcast)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Interface enumeration failed: %s", err)
        if not broadcast_addrs:
            broadcast_addrs.add("255.255.255.255")
        return list(broadcast_addrs)

    async def discover_devices(self, timeout: int = DISCOVERY_TIMEOUT) -> list[dict]:
        """Discover Marstek devices on the network.

        Sends repeated broadcasts and collects responses with id=0. Since
        this client owns its own ephemeral socket, discovery does not
        interfere with other clients' polling — no pause/resume gymnastics
        needed.
        """
        devices: list[dict] = []
        discovered_macs: set[str] = set()

        def handler(message, addr):
            result = message.get("result")
            if message.get("id") != 0 or not isinstance(result, dict):
                return
            ble_mac = result.get("ble_mac")
            if not ble_mac or ble_mac in discovered_macs:
                return
            discovered_macs.add(ble_mac)
            devices.append({
                "name": result.get("device", "Unknown"),
                "ip": addr[0],
                "mac": ble_mac,
                "firmware": result.get("ver", 0),
                "ble_mac": ble_mac,
                "wifi_mac": result.get("wifi_mac"),
                "wifi_name": result.get("wifi_name"),
            })
            _LOGGER.info("Discovered: %s", devices[-1])

        self.register_handler(handler)
        try:
            end_time = _now() + timeout
            broadcast_msg = json.dumps({
                "id": 0,
                "method": METHOD_GET_DEVICE,
                "params": {"ble_mac": "0"},
            })
            broadcast_addrs = self._get_broadcast_addresses()
            _LOGGER.debug("Broadcasting discovery on: %s", broadcast_addrs)
            while _now() < end_time:
                for addr in broadcast_addrs:
                    if self.transport:
                        try:
                            self.transport.sendto(broadcast_msg.encode(), (addr, self.remote_port))
                        except Exception as err:  # pylint: disable=broad-except
                            _LOGGER.debug("Discovery send to %s failed: %s", addr, err)
                await _sleep(DISCOVERY_BROADCAST_INTERVAL)
            # Tail wait for slow responders
            await _sleep(2)
        finally:
            self.unregister_handler(handler)
            _LOGGER.info("Discovery complete: %d device(s)", len(devices))
        return devices

    # ---- API method helpers ------------------------------------------------

    async def get_device_info(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_GET_DEVICE, {"ble_mac": "0"},
            timeout=timeout, max_attempts=max_attempts,
        )

    async def get_wifi_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_WIFI_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_ble_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_BLE_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_battery_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_BATTERY_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_pv_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_PV_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_es_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_ES_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_es_mode(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_ES_MODE, timeout=timeout, max_attempts=max_attempts,
        )

    async def get_em_status(self, *, timeout=None, max_attempts=None):
        return await self.send_command(
            METHOD_EM_STATUS, timeout=timeout, max_attempts=max_attempts,
        )

    async def set_es_mode(self, config: dict) -> bool:
        """Change the operating mode. False = refused by the battery.

        Raises MarstekAPIError when the battery does not answer at all, so
        callers no longer report a lost datagram as a refusal.
        """
        # A battery that stopped answering (breaker open or probing) gets one
        # window with fewer frames; an answer closes the breaker as usual.
        windows, resend_interval = (
            (1, RESEND_INTERVAL_DEGRADED) if self.breaker_tripped
            else (WRITE_COMMAND_MAX_ATTEMPTS, RESEND_INTERVAL)
        )
        result = await self.send_command(
            METHOD_ES_SET_MODE, {"id": 0, "config": config},
            timeout=WRITE_COMMAND_TIMEOUT,
            max_attempts=windows,
            resend_interval=resend_interval,
            give_up_after=WRITE_COMMAND_GIVE_UP,
        )
        if result is None:
            raise MarstekAPIError(
                f"No answer from {self.host} to {METHOD_ES_SET_MODE} "
                f"after {windows} window(s) of {WRITE_COMMAND_TIMEOUT} s at most"
            )
        return bool(result.get("set_result"))


class MarstekProtocol(asyncio.DatagramProtocol):
    """Per-client UDP protocol.

    Unlike the legacy shared-protocol design, this protocol is owned by a
    single ``MarstekUDPClient``. Every datagram it receives is dispatched
    directly to that one client — no list, no filter, no shared state.

    Pending dispatch tasks are kept in a strong-reference set to prevent
    garbage collection mid-flight.
    """

    def __init__(self, client: MarstekUDPClient) -> None:
        self.client = client
        self._pending_tasks: set[asyncio.Task] = set()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        task = asyncio.create_task(self.client._handle_message(data, addr))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.error("UDP protocol error (host=%s): %s", self.client.host, exc)

    def connection_lost(self, exc: Exception | None) -> None:
        self.client._on_connection_lost(self, exc)


class MarstekAPIError(Exception):
    """Exception raised when the Marstek device returns a JSON-RPC error."""


class MarstekClientClosed(MarstekAPIError):
    """The client was closed (entry reloading or stopping): nothing more is sent."""


class MarstekResponseError(MarstekAPIError):
    """The battery answered with a JSON-RPC error (it did answer)."""
