# `cocotb-bfm` Documentation

Modern, statically typed **Bus**, **Driver**, **Monitor**, **Reset**, and **Scoreboard** primitives for **cocotb 2.0+** with first-class **SystemVerilog `interface`** support.

## Installation

```bash
pip install cocotb-bfm

# Optional SystemVerilog `struct packed` / `enum` code generator (`pyslang`):
pip install "cocotb-bfm[codegen]"
```

## Quick Example

```python
from dataclasses import dataclass
import cocotb
from cocotb.handle import HierarchyObject, LogicArrayObject, LogicObject
from cocotb.triggers import RisingEdge
from cocotb_bfm import Bus, Direction, Driver, Monitor, Reset, Scoreboard, signal


class StreamBus(Bus):
    valid: LogicObject = signal(direction=Direction.INITIATOR, idle_value=0)
    data: LogicArrayObject = signal(direction=Direction.INITIATOR)
    ready: LogicObject | None = signal(default=None, direction=Direction.TARGET)


@dataclass(frozen=True)
class StreamTx:
    data: int


class StreamDriver(Driver[StreamBus, StreamTx]):
    async def _drive_transaction(self, tx: StreamTx) -> None:
        self.bus.valid.value = 1
        self.bus.data.value = tx.data
        while True:
            await RisingEdge(self.clock)
            if self.bus.ready is None or int(self.bus.ready.value):
                break
        self.bus.valid.value = 0


class StreamMonitor(Monitor[StreamBus, StreamTx]):
    async def _monitor_loop(self) -> None:
        while True:
            await RisingEdge(self.clock)
            if int(self.bus.valid.value) and (
                self.bus.ready is None or int(self.bus.ready.value)
            ):
                self._emit(StreamTx(data=self.bus.data.value.to_unsigned()))


@cocotb.test()
async def test_loopback(dut: HierarchyObject) -> None:
    rx_bus = StreamBus.from_interface(dut.rx_if)
    tx_bus = StreamBus.from_prefix(dut, "tx")
    rst = Reset(dut.rst_n, active_low=True, sync=True)

    async with (
        StreamDriver(rx_bus, dut.clk, reset=rst) as drv,
        StreamMonitor(tx_bus, dut.clk, reset=rst) as mon,
        Scoreboard(name="loopback") as sb,
    ):
        tx_ch = sb.add_channel("tx", mon)
        tx_ch.expect(StreamTx(data=0xAB))
        await drv.send(StreamTx(data=0xAB))
        await sb.wait_drained(timeout=100, unit="ns")
```

```{toctree}
:maxdepth: 2
:caption: Core API Reference

api/bus
api/components
api/scoreboard
api/compat
api/exceptions
```

```{toctree}
:maxdepth: 2
:caption: Optional Utilities

utilities/sv_codegen
```
