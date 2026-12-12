"""Low-overhead adapters for ``cocotbext-*`` and legacy ``cocotb-bus`` interop.

Provides thin shims for incremental migration between legacy ``cocotb-bus`` /
``cocotbext-*`` testbenches and ``cocotb-bfm``:

- :class:`AsyncSourceAdapter`: Adapts ``recv()`` / ``read()`` sinks (e.g.
  ``cocotbext-axi``, ``cocotbext-uart``, ``cocotbext-spi``) to
  :class:`~cocotb_bfm.MonitorProtocol`.
- :class:`QueueAdapter`: Adapts a :class:`cocotb.queue.Queue` to
  :class:`~cocotb_bfm.MonitorProtocol`.
- :func:`as_legacy_bus` / :class:`LegacyBusShim`: Wraps a typed
  :class:`~cocotb_bfm.Bus` as a ``cocotb_bus.bus.Bus`` (supporting ``_signals``,
  ``drive()``, ``capture()``, and ``sample()``).
- :func:`as_legacy_monitor` / :class:`LegacyMonitorShim`: Wraps any
  :class:`~cocotb_bfm.MonitorProtocol` for
  ``cocotb_bus.scoreboard.Scoreboard.add_interface()``.

Note:
    Going the other direction—feeding an existing ``cocotb_bus.monitors.BusMonitor``
    into :class:`~cocotb_bfm.Scoreboard`—requires no adapter at all because
    ``BusMonitor`` already implements ``name`` and ``add_callback()``.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import cocotb
from cocotb.queue import Queue, QueueEmpty
from cocotb.task import Task

from cocotb_bfm.bus.base import Bus
from cocotb_bfm.components.base import Component
from cocotb_bfm.components.monitor import MonitorProtocol

TxT = TypeVar("TxT")

if TYPE_CHECKING:
    _RealCocotbBus = object
    _RealCocotbMonitor = object
else:
    try:
        from cocotb_bus.bus import Bus as _RealCocotbBus
    except ModuleNotFoundError:
        _RealCocotbBus = object

    try:
        from cocotb_bus.monitors import Monitor as _RealCocotbMonitor
    except ModuleNotFoundError:
        _RealCocotbMonitor = object


class AsyncSourceAdapter(Component, Generic[TxT]):
    """Adapt any ``cocotbext-*`` async sink (``recv()``/``read()``) to a monitor.

    Allows sinks from ``cocotbext-axi`` (``AxiStreamSink.recv``), ``cocotbext-uart``
    (``UartSink.read``), ``cocotbext-spi`` (``SpiMaster.read``), or any custom async
    pull function to feed directly into :class:`~cocotb_bfm.scoreboard.Scoreboard`
    or legacy ``cocotb_bus.scoreboard.Scoreboard`` (via :func:`as_legacy_monitor`).

    Like all ``cocotb-bfm`` components, :class:`AsyncSourceAdapter` does not start
    polling in ``__init__``; start it with ``async with`` or ``start()`` / ``stop()``.

    Example:
        Pipe a ``cocotbext-axi`` ``AxiStreamSink`` directly into ``Scoreboard``::

            axis_sink = AxiStreamSink(AxiStreamBus.from_prefix(dut, "m_axis"), dut.clk)
            adapter = AsyncSourceAdapter(
                axis_sink.recv,
                name="m_axis_mon",
                transform=lambda frame: bytes(frame.tdata),
            )

            async with adapter, Scoreboard(name="axis_sb") as sb:
                egress = sb.add_channel("egress", adapter)
                egress.expect(bytes.fromhex("deadbeef"))
                await drive_packet(dut)
                await sb.wait_drained(timeout=200, unit="ns")
    """

    def __init__(
        self,
        pull: Callable[[], Awaitable[TxT]],
        *,
        name: str = "AsyncSourceAdapter",
        transform: Callable[[TxT], Any] | None = None,
    ) -> None:
        """Initialize an adapter polling ``pull`` into registered callbacks.

        Args:
            pull: Zero-argument async callable returning the next transaction.
            name: Human-readable component name for logging and scoreboards.
            transform: Optional function transforming each pulled item before emission.
        """
        super().__init__(name=name)
        self._pull = pull
        self._transform = transform
        self._callbacks: list[Callable[[Any], Any]] = []
        self._count: int = 0
        self._async_cb_queue: Queue[Awaitable[Any]] = Queue()
        self._async_cb_task: Task[None] | None = None

    @classmethod
    def from_sink(
        cls,
        sink: Any,
        *,
        method: str | None = None,
        name: str | None = None,
        transform: Callable[[Any], Any] | None = None,
    ) -> AsyncSourceAdapter[Any]:
        """Auto-detect ``recv`` or ``read`` on a ``cocotbext-*`` sink object.

        Args:
            sink: Object exposing an async ``recv()``, ``read()``, or ``method``
                coroutine.
            method: Explicit method name on ``sink`` when not named ``recv``/``read``.
            name: Optional component name (defaults to ``type(sink).__name__``).
            transform: Optional function converting each raw item before emission.

        Returns:
            A configured (not yet started) :class:`AsyncSourceAdapter`.

        Example:
            Adapt a ``UartSink`` (``read()``) or custom sink (``pop_frame()``)::

                uart_mon = AsyncSourceAdapter.from_sink(
                    uart_sink,
                    transform=int,
                )
                custom_mon = AsyncSourceAdapter.from_sink(
                    pkt_rx,
                    method="pop_frame",
                    name="pkt_egress",
                )
        """
        if method is not None:
            pull_fn = getattr(sink, method)
        elif callable(getattr(sink, "recv", None)):
            pull_fn = sink.recv
        elif callable(getattr(sink, "read", None)):
            pull_fn = sink.read
        else:
            raise TypeError(
                f"Cannot adapt {type(sink).__name__}: expected a 'recv' or 'read' "
                "coroutine method, or pass method='...' explicitly."
            )
        resolved_name = name if name is not None else type(sink).__name__
        return cls(pull_fn, name=resolved_name, transform=transform)

    @property
    def count(self) -> int:
        """Total number of transactions forwarded by this adapter."""
        return self._count

    def add_callback(self, callback: Callable[[Any], Any]) -> Callable[[Any], Any]:
        """Register a sync or async callback invoked for every pulled item."""
        if callback not in self._callbacks:
            self._callbacks.append(callback)
        return callback

    def remove_callback(self, callback: Callable[[Any], Any]) -> None:
        """Unregister a previously registered callback."""
        self._callbacks.remove(callback)

    def _enqueue_async_cb(self, awaitable: Awaitable[Any]) -> None:
        if self._async_cb_task is None or self._async_cb_task.done():
            self._async_cb_task = cocotb.start_soon(self._async_cb_worker())
        self._async_cb_queue.put_nowait(awaitable)

    async def _async_cb_worker(self) -> None:
        while True:
            awaitable = await self._async_cb_queue.get()
            await awaitable

    async def _on_stop(self) -> None:
        cb_task = self._async_cb_task
        if cb_task is not None and not cb_task.done():
            cb_task.cancel()
            with contextlib.suppress(CancelledError):
                await cb_task
        self._async_cb_task = None
        while not self._async_cb_queue.empty():
            with contextlib.suppress(QueueEmpty):
                pending_coro = self._async_cb_queue.get_nowait()
                close_fn = getattr(pending_coro, "close", None)
                if callable(close_fn):
                    close_fn()

    async def _run(self) -> None:
        while True:
            item = await self._pull()
            out = self._transform(item) if self._transform is not None else item
            self._count += 1
            for cb in list(self._callbacks):
                res = cb(out)
                if inspect.isawaitable(res):
                    self._enqueue_async_cb(res)


class QueueAdapter(AsyncSourceAdapter[TxT]):
    """Adapt a cocotb 2.0 :class:`~cocotb.queue.Queue` to :class:`MonitorProtocol`.

    Useful when ad-hoc coroutine tasks push observed items onto a
    :class:`~cocotb.queue.Queue` and you want to verify them with
    :class:`~cocotb_bfm.Scoreboard` matchers and ``wait_drained()``.

    Example:
        Feed a ``cocotb.queue.Queue`` into a ``Scoreboard`` channel::

            rx_queue: Queue[int] = Queue()

            async with (
                QueueAdapter(rx_queue, name="rx_q") as q_mon,
                Scoreboard(name="q_sb") as sb,
            ):
                ch = sb.add_channel("rx", q_mon)
                ch.expect_many([0x10, 0x20])
                await rx_queue.put(0x10)
                await rx_queue.put(0x20)
                await sb.wait_drained(timeout=50, unit="ns")
    """

    def __init__(
        self,
        queue: Queue[TxT],
        *,
        name: str = "QueueAdapter",
        transform: Callable[[TxT], Any] | None = None,
    ) -> None:
        """Initialize an adapter consuming items from ``queue``."""
        super().__init__(queue.get, name=name, transform=transform)
        self.queue = queue


class _LegacyCapture(dict[str, Any]):
    """Immutable attribute-accessible snapshot matching ``cocotb_bus.bus.Bus``."""

    def __getattr__(self, name: str) -> Any:
        if name in self:
            return self[name]
        raise RuntimeError(f"Signal {name} not present in bus")

    def __setattr__(self, name: str, value: Any) -> None:
        raise RuntimeError("Modifying a bus capture is not supported")

    def __delattr__(self, name: str) -> None:
        raise RuntimeError("Modifying a bus capture is not supported")


class LegacyBusShim(_RealCocotbBus):
    """Present a typed :class:`Bus` as a legacy ``cocotb_bus.bus.Bus``.

    - Subclasses ``cocotb_bus.bus.Bus`` when ``cocotb-bus`` is installed so
      ``isinstance(shim, cocotb_bus.bus.Bus)`` evaluates to ``True``.
    - Populates ``_signals`` with all bound (non-``None``) signal handles (including
      flattened sub-bus signals when ``flatten_sub_buses=True``), matching real
      ``cocotb_bus.bus.Bus._add_signal``.
    - Raises ``AttributeError`` when accessing an unbound optional signal or sub-bus so
      ``hasattr(shim, "tkeep")`` returns ``False`` (matching legacy ``cocotb-bus`` and
      preventing ``None.value`` crashes in ``cocotbext-*`` extensions).
    - Implements self-contained ``drive()``, ``capture()``, and ``sample()`` so
      behavior is identical whether or not ``cocotb-bus`` is installed.

    Example:
        Bind a typed ``Bus`` to a SystemVerilog ``interface`` and use legacy
        ``capture()`` / ``drive()`` or attach it to a ``cocotb_bus`` driver::

            in_bus = ByteStreamBus.from_interface(dut.in_if)
            shim = as_legacy_bus(in_bus, name="in_if", entity=dut)

            assert not hasattr(shim, "keep")  # unbound optional signal -> False
            snap = shim.capture()             # immutable attribute/dict snapshot
            legacy_drv.bus = shim             # works with cocotb_bus BusDriver
    """

    def __init__(
        self,
        bus: Bus,
        *,
        name: str | None = None,
        entity: Any = None,
        flatten_sub_buses: bool = True,
        sub_bus_separator: str = "_",
    ) -> None:
        """Wrap ``bus`` without invoking ``cocotb_bus.bus.Bus.__init__``."""
        # Intentionally bypass cocotb_bus.bus.Bus.__init__ so handles come from `bus`.
        self._bus = bus
        self._name = name if name is not None else type(bus).__name__
        self._entity = entity
        self._sub_shims: dict[str, LegacyBusShim] = {}
        specs = bus.signal_specs()
        self._signals: dict[str, Any] = {
            k: getattr(bus, k) for k in specs if getattr(bus, k) is not None
        }
        self._optional_signals: dict[str, Any] = {
            k: getattr(bus, k)
            for k, s in specs.items()
            if s.optional and getattr(bus, k) is not None
        }
        for sub_name, sub_spec in bus.sub_bus_specs().items():
            sub_val = getattr(bus, sub_name)
            if sub_val is None:
                continue
            sub_shim = LegacyBusShim(
                sub_val,
                name=f"{self._name}.{sub_name}",
                entity=entity,
                flatten_sub_buses=flatten_sub_buses,
                sub_bus_separator=sub_bus_separator,
            )
            self._sub_shims[sub_name] = sub_shim
            if flatten_sub_buses:
                sep = (
                    sub_spec.separator
                    if sub_spec.separator is not None
                    else sub_bus_separator
                )
                for sig_name, sig_hdl in sub_shim._signals.items():
                    self._signals[f"{sub_name}{sep}{sig_name}"] = sig_hdl
                if sub_spec.optional:
                    for sig_name, sig_hdl in sub_shim._signals.items():
                        self._optional_signals[f"{sub_name}{sep}{sig_name}"] = sig_hdl
                else:
                    for sig_name, sig_hdl in sub_shim._optional_signals.items():
                        self._optional_signals[f"{sub_name}{sep}{sig_name}"] = sig_hdl

    def __getattr__(self, item: str) -> Any:
        if item in self._sub_shims:
            return self._sub_shims[item]
        if item in self._bus.sub_bus_specs():
            raise AttributeError(
                f"Optional sub-bus {item!r} is not present on {self._name!r}"
            )
        specs = self._bus.signal_specs()
        if item in specs:
            val = getattr(self._bus, item)
            if val is None:
                raise AttributeError(
                    f"Optional signal {item!r} is not present on {self._name!r}"
                )
            return val
        if item in self._signals:
            return self._signals[item]
        return getattr(self._bus, item)

    def drive(self, obj: Any, strict: bool = False) -> None:
        """Legacy ``cocotb_bus.bus.Bus.drive(obj, strict=False)`` compatibility."""
        for attr_name, hdl in self._signals.items():
            if not hasattr(obj, attr_name):
                if strict:
                    raise AttributeError(
                        f"Unable to drive {self._name}.{attr_name}: missing on "
                        f"{type(obj).__qualname__}"
                    )
                continue
            hdl.value = getattr(obj, attr_name)

    def capture(self) -> _LegacyCapture:
        """Legacy ``cocotb_bus.bus.Bus.capture()`` compatibility."""
        captured = _LegacyCapture()
        for attr_name, hdl in self._signals.items():
            captured[attr_name] = hdl.value
        return captured

    def sample(self, obj: Any, strict: bool = False) -> None:
        """Legacy ``cocotb_bus.bus.Bus.sample(obj, strict=False)`` compatibility."""
        entity_name = getattr(self._entity, "_name", None)
        bus_label = f"{entity_name}.{self._name}" if entity_name else self._name
        for attr_name, hdl in self._signals.items():
            if not hasattr(obj, attr_name):
                if strict:
                    raise AttributeError(
                        f"Unable to sample from {bus_label}: {type(obj).__qualname__} "
                        f"is missing attribute {attr_name!r}"
                    )
                continue
            try:
                getattr(obj, attr_name).set_binstr(hdl.value.get_binstr())
            except AttributeError:
                setattr(obj, attr_name, hdl.value)

    def __repr__(self) -> str:
        return f"LegacyBusShim({self._bus!r})"


class LegacyMonitorShim(_RealCocotbMonitor):
    """Wrap any :class:`MonitorProtocol` as a ``cocotb_bus.monitors.Monitor``.

    Real ``cocotb_bus.scoreboard.Scoreboard.add_interface()`` performs an explicit
    ``isinstance(monitor, cocotb_bus.monitors.Monitor)`` check. ``LegacyMonitorShim``
    satisfies that ``isinstance`` check **without** invoking ``Monitor.__init__`` (which
    would spawn a broken ``_monitor_recv`` coroutine) and forwards ``add_callback``
    directly to the wrapped ``cocotb_bfm`` monitor or adapter.

    Example:
        Feed a ``cocotb_bfm.Monitor`` into a legacy ``cocotb_bus`` scoreboard::

            from cocotb_bus.scoreboard import Scoreboard as LegacyScoreboard

            out_mon = ByteStreamMonitor(out_bus, dut.clk)
            expected: list[ByteTx] = [ByteTx(data=0x42)]
            legacy_sb = LegacyScoreboard(dut)
            legacy_sb.add_interface(as_legacy_monitor(out_mon), expected)

            async with out_mon:
                await drv.send(ByteTx(data=0x42))
                await ClockCycles(dut.clk, 4)
            assert legacy_sb.result
    """

    def __init__(self, monitor: MonitorProtocol[Any]) -> None:
        """Wrap ``monitor`` while bypassing ``cocotb_bus.monitors.Monitor.__init__``."""
        # Intentionally bypass cocotb_bus.monitors.Monitor.__init__!
        self._monitor = monitor
        self.name: str = monitor.name
        self.log: logging.Logger = logging.getLogger(f"cocotb.monitor.{monitor.name}")

    def add_callback(self, callback: Callable[[Any], Any]) -> Any:
        """Forward ``callback`` registration to the wrapped monitor."""
        return self._monitor.add_callback(callback)

    def __repr__(self) -> str:
        return f"LegacyMonitorShim({self._monitor!r})"


def as_legacy_bus(
    bus: Bus,
    *,
    name: str | None = None,
    entity: Any = None,
    flatten_sub_buses: bool = True,
    sub_bus_separator: str = "_",
) -> LegacyBusShim:
    """Wrap a typed :class:`Bus` in a :class:`LegacyBusShim` for legacy code.

    Args:
        bus: Bound :class:`~cocotb_bfm.Bus` instance to expose as a legacy bus.
        name: Logical bus name used in error messages (defaults to bus class name).
        entity: Optional parent HDL entity stored as ``_entity`` for legacy consumers.
        flatten_sub_buses: Include child ``sub_bus()`` handles in ``_signals`` as
            ``"<sub_name><sep><sig>"`` while also exposing nested shims as attributes.
        sub_bus_separator: Default separator when flattening child ``sub_bus()`` names.

    Returns:
        A :class:`LegacyBusShim` compatible with ``cocotb_bus.bus.Bus``.

    Example:
        Drive a SystemVerilog ``interface`` with a legacy ``BusDriver`` or flatten a
        hierarchical AXI-style composite ``Bus``::

            # 1. Swap onto an existing cocotb_bus BusDriver subclass
            legacy_drv = LegacyByteDriver(dut, "legacy_in", dut.clk)
            legacy_drv.bus = as_legacy_bus(
                ByteStreamBus.from_interface(dut.in_if),
                name="in_if",
                entity=dut,
            )

            # 2. Flatten hierarchical sub-buses without separator (e.g. "awvalid")
            axi_shim = as_legacy_bus(axi_bus, sub_bus_separator="")
    """
    return LegacyBusShim(
        bus,
        name=name,
        entity=entity,
        flatten_sub_buses=flatten_sub_buses,
        sub_bus_separator=sub_bus_separator,
    )


def as_legacy_monitor(monitor: MonitorProtocol[Any]) -> LegacyMonitorShim:
    """Wrap ``monitor`` for ``cocotb_bus.scoreboard.Scoreboard.add_interface()``.

    Args:
        monitor: Any :class:`~cocotb_bfm.Monitor`, :class:`AsyncSourceAdapter`, or
            :class:`QueueAdapter` implementing :class:`~cocotb_bfm.MonitorProtocol`.

    Returns:
        A :class:`LegacyMonitorShim` that passes ``isinstance(..., Monitor)`` checks in
        ``cocotb_bus.scoreboard.Scoreboard``.

    Example:
        Attach a modern ``Monitor`` or ``AsyncSourceAdapter`` to legacy ``Scoreboard``::

            expected: list[int] = [0xA5, 0x5A]
            legacy_sb = LegacyScoreboard(dut)
            legacy_sb.add_interface(as_legacy_monitor(egress_mon), expected)
    """
    return LegacyMonitorShim(monitor)
