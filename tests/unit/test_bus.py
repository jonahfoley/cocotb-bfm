"""Unit tests for typed ``Bus`` definitions, resolvers, validation, and helpers."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cocotb.handle import Immediate, LogicArrayObject, LogicObject
from cocotb.types import Range
from cocotb_bus.bus import Bus as LegacyCocotbBus  # type: ignore[import-untyped]

from cocotb_bfm import (
    Bus,
    BusBindingError,
    BusDirectionError,
    Direction,
    Role,
    SignalNotFoundError,
    SignalTypeError,
    SignalWidthError,
    as_legacy_bus,
    signal,
    sub_bus,
)
from tests.unit.fakes import (
    FakeHierarchyArrayObject,
    FakeHierarchyObject,
    FakeLogicArrayObject,
    FakeLogicObject,
)


class StreamBus(Bus):
    valid: LogicObject = signal(direction=Direction.INITIATOR, idle_value=0)
    data: LogicArrayObject = signal(
        direction=Direction.INITIATOR, min_width=8, max_width=64
    )
    ready: LogicObject | None = signal(
        default=None, direction=Direction.TARGET, idle_value=1
    )
    last: LogicObject | None = signal(
        default=None, aliases=("tlast", "eop"), idle_value=0
    )


class ExtendedStreamBus(StreamBus):
    tid: LogicArrayObject | None = signal(default=None, width=4)


class DualBus(Bus):
    tx: StreamBus = sub_bus(hdl_name="tx")
    rx: StreamBus | None = sub_bus(default=None, hdl_name="rx")


class KeywordSignalBus(Bus):
    in_sig: LogicObject = signal(hdl_name="in")
    from_sig: LogicObject = signal(hdl_name="from")


def _make_stream_scope(
    prefix: str = "",
    sep: str = "_",
    *,
    with_ready: bool = True,
) -> FakeHierarchyObject:
    p = f"{prefix}{sep}" if prefix else ""
    children: dict[str, object] = {
        f"{p}valid": FakeLogicObject(f"{p}valid"),
        f"{p}data": FakeLogicArrayObject(f"{p}data", width=16),
    }
    if with_ready:
        children[f"{p}ready"] = FakeLogicObject(f"{p}ready")
    return FakeHierarchyObject("dut", children)


def test_direct_constructor_and_optional_defaults() -> None:
    v = FakeLogicObject("valid")
    d = FakeLogicArrayObject("data", width=8)
    bus = StreamBus(valid=v, data=d)

    assert bus.valid is v
    assert bus.data is d
    assert bus.ready is None
    assert bus.last is None
    assert bus.present_signals() == ("valid", "data")
    assert bus.missing_optional_signals() == ("ready", "last")


def test_direct_constructor_rejects_missing_or_extra_args() -> None:
    v = FakeLogicObject("valid")
    with pytest.raises(TypeError, match="missing required signal argument: 'data'"):
        StreamBus(valid=v)  # type: ignore[call-arg]  # ty: ignore[missing-argument]

    d = FakeLogicArrayObject("data", width=8)
    with pytest.raises(TypeError, match="unexpected keyword argument 'bogus'"):
        StreamBus(
            valid=v,
            data=d,
            bogus=v,  # type: ignore[call-arg]  # ty: ignore[unknown-argument]
        )


def test_from_interface_and_aliases_and_overrides() -> None:
    sv_if = FakeHierarchyObject(
        "rx_if",
        {
            "valid": FakeLogicObject("valid", path="dut.rx_if.valid"),
            "data": FakeLogicArrayObject("data", width=32, path="dut.rx_if.data"),
            "tlast": FakeLogicObject("tlast", path="dut.rx_if.tlast"),
            "alt_rdy": FakeLogicObject("alt_rdy", path="dut.rx_if.alt_rdy"),
        },
        path="dut.rx_if",
    )

    bus = StreamBus.from_interface(sv_if, overrides={"ready": "alt_rdy"})
    assert bus.valid is sv_if["valid"]
    assert bus.data is sv_if["data"]
    assert bus.last is sv_if["tlast"]
    assert bus.ready is sv_if["alt_rdy"]


def test_from_interface_handles_python_keyword_hdl_names() -> None:
    sv_if = FakeHierarchyObject(
        "kw_if",
        {
            "in": FakeLogicObject("in"),
            "from": FakeLogicObject("from"),
        },
    )
    bus = KeywordSignalBus.from_interface(sv_if)
    assert bus.in_sig is sv_if["in"]
    assert bus.from_sig is sv_if["from"]


def test_from_interface_array() -> None:
    lanes = FakeHierarchyArrayObject(
        "lanes_if",
        [
            FakeHierarchyObject(
                f"lanes_if[{i}]",
                {
                    "valid": FakeLogicObject("valid", path=f"dut.lanes_if[{i}].valid"),
                    "data": FakeLogicArrayObject(
                        "data", 8, path=f"dut.lanes_if[{i}].data"
                    ),
                },
                path=f"dut.lanes_if[{i}]",
            )
            for i in range(3)
        ],
    )
    buses = StreamBus.from_interface_array(lanes)
    assert len(buses) == 3
    for i, bus in enumerate(buses):
        assert bus.valid is lanes[i]["valid"]
        assert bus.data is lanes[i]["data"]


def test_from_prefix_and_suffix_and_case_insensitive() -> None:
    dut = FakeHierarchyObject(
        "dut",
        {
            "S_AXIS_VALID_I": FakeLogicObject("S_AXIS_VALID_I"),
            "S_AXIS_DATA_I": FakeLogicArrayObject("S_AXIS_DATA_I", 16),
            "S_AXIS_READY_I": FakeLogicObject("S_AXIS_READY_I"),
        },
    )
    bus = StreamBus.from_prefix(dut, "s_axis", suffix="_i", case_insensitive=True)
    assert bus.valid is dut["S_AXIS_VALID_I"]
    assert bus.data is dut["S_AXIS_DATA_I"]
    assert bus.ready is dut["S_AXIS_READY_I"]


def test_from_mapping_with_dotted_and_indexed_paths() -> None:
    lane0 = FakeHierarchyObject(
        "lane0",
        {"vld": FakeLogicObject("vld"), "dat": FakeLogicArrayObject("dat", 8)},
    )
    dut = FakeHierarchyObject(
        "dut", {"lanes": FakeHierarchyArrayObject("lanes", [lane0])}
    )
    direct_rdy = FakeLogicObject("external_rdy")

    bus = StreamBus.from_mapping(
        dut,
        {
            "valid": "lanes[0].vld",
            "data": "lanes[0].dat",
            "ready": direct_rdy,
        },
    )
    assert bus.valid is lane0["vld"]
    assert bus.data is lane0["dat"]
    assert bus.ready is direct_rdy


def test_from_regex() -> None:
    dut = FakeHierarchyObject(
        "dut",
        {
            "u0_ch3_valid_q": FakeLogicObject("u0_ch3_valid_q"),
            "u0_ch3_data_q": FakeLogicArrayObject("u0_ch3_data_q", 8),
        },
    )
    bus = StreamBus.from_regex(dut, r"u0_ch3_(?P<signal>[a-z]+)_q")
    assert bus.valid is dut["u0_ch3_valid_q"]
    assert bus.data is dut["u0_ch3_data_q"]
    assert bus.ready is None


def test_nested_sub_bus_on_nested_sv_interface_and_flat_fallback() -> None:
    # Nested SV interface
    nested = FakeHierarchyObject(
        "top_if",
        {
            "tx": _make_stream_scope(),
            "rx": _make_stream_scope(with_ready=False),
        },
    )
    bus = DualBus.from_interface(nested)
    assert bus.tx.valid is nested["tx"]["valid"]
    assert bus.rx is not None
    assert bus.rx.data is nested["rx"]["data"]
    assert bus.rx.ready is None

    # Flat signals inside a single interface (optional rx omitted)
    flat_if = FakeHierarchyObject(
        "flat_if",
        {
            "tx_valid": FakeLogicObject("tx_valid"),
            "tx_data": FakeLogicArrayObject("tx_data", 8),
        },
    )
    flat_bus = DualBus.from_interface(flat_if)
    assert flat_bus.tx.valid is flat_if["tx_valid"]
    assert flat_bus.rx is None


def test_1bit_vector_tolerance_and_strict_mode() -> None:
    onebit: Any = FakeLogicArrayObject("valid_vec", width=1)
    eightbit = FakeLogicArrayObject("data", width=8)

    # Default (strict_types=False): 1-bit LogicArrayObject accepted on LogicObject
    # field.
    bus = StreamBus(valid=onebit, data=eightbit)
    assert bus.valid is onebit

    # Multi-bit vector rejected on LogicObject field even in non-strict mode.
    bad_scalar: Any = eightbit
    with pytest.raises(
        SignalTypeError, match="expected LogicObject, got FakeLogicArrayObject"
    ):
        StreamBus(valid=bad_scalar, data=eightbit)

    # strict_types=True rejects 1-bit LogicArrayObject with helpful hint.
    scope = FakeHierarchyObject("dut", {"valid": onebit, "data": eightbit})
    with pytest.raises(SignalTypeError, match="strict_types=False"):
        StreamBus.from_interface(scope, strict_types=True)


def test_width_validation_and_inheritance() -> None:
    v = FakeLogicObject("valid")
    too_narrow = FakeLogicArrayObject("data", width=4)
    with pytest.raises(SignalWidthError, match="expected width >= 8, got 4"):
        StreamBus(valid=v, data=too_narrow)

    good_data = FakeLogicArrayObject("data", width=8)
    bad_tid = FakeLogicArrayObject("tid", width=5)
    with pytest.raises(SignalWidthError, match="expected width 4, got 5"):
        ExtendedStreamBus(valid=v, data=good_data, tid=bad_tid)

    good_tid = FakeLogicArrayObject("tid", width=4)
    ext = ExtendedStreamBus(valid=v, data=good_data, tid=good_tid)
    assert ext.tid is good_tid


def test_helpful_not_found_diagnostics() -> None:
    dut = FakeHierarchyObject("dut", {"vlaid": FakeLogicObject("vlaid")})
    with pytest.raises(SignalNotFoundError, match="Did you mean: 'vlaid'"):
        StreamBus.from_interface(dut)

    empty_if = FakeHierarchyObject("empty_if", {})
    with pytest.raises(SignalNotFoundError, match="Verilator"):
        StreamBus.from_interface(empty_if)


def test_sample_drive_direction_and_drive_idle() -> None:
    @dataclass
    class Tx:
        valid: int
        data: int

    bus = StreamBus.from_interface(_make_stream_scope())
    bus.drive(Tx(valid=1, data=0xBEEF), role=Role.INITIATOR)
    snap = bus.sample()
    assert int(snap["valid"]) == 1
    assert snap["data"].to_unsigned() == 0xBEEF

    # Role enforcement prevents initiator from driving TARGET signal 'ready'.
    with pytest.raises(BusDirectionError, match="cannot be driven by role 'initiator'"):
        bus.drive({"ready": 1}, role=Role.INITIATOR)

    # Action wrapping works (Immediate).
    bus.drive({"valid": 0}, role=Role.INITIATOR, action=Immediate)
    assert isinstance(bus.valid, FakeLogicObject)
    assert isinstance(bus.valid.last_action, Immediate)

    # drive_idle respects role.
    assert bus.ready is not None
    bus.ready.value = 0
    bus.valid.value = 1
    bus.drive_idle(role=Role.INITIATOR)
    assert int(bus.valid.value) == 0
    assert int(bus.ready.value) == 0
    bus.drive_idle(role=Role.TARGET)
    assert int(bus.ready.value) == 1

    # Unknown signal raises in strict mode, ignored in non-strict mode.
    with pytest.raises(BusBindingError, match="unknown signal"):
        bus.drive({"nope": 1}, strict=True)
    bus.drive({"nope": 1}, strict=False)


def test_legacy_bus_shim() -> None:
    # Unbound optional signals (`ready`, `last`) must NOT appear on `hasattr()` or
    # `_signals`, whereas bound optional signals MUST appear in `_signals`—matching
    # real `cocotb_bus.bus.Bus`!
    bus_minimal = StreamBus.from_interface(_make_stream_scope(with_ready=False))
    shim_min = as_legacy_bus(bus_minimal, name="axis_min")
    assert isinstance(shim_min, LegacyCocotbBus)
    assert shim_min.valid is bus_minimal.valid
    assert shim_min.data is bus_minimal.data
    assert set(shim_min._signals.keys()) == {"valid", "data"}
    assert shim_min._optional_signals == {}
    assert not hasattr(shim_min, "ready")
    assert not hasattr(shim_min, "last")

    bus_with_rdy = StreamBus.from_interface(_make_stream_scope(with_ready=True))
    shim_full = as_legacy_bus(bus_with_rdy, name="axis_full")
    assert hasattr(shim_full, "ready")
    assert set(shim_full._signals.keys()) == {"valid", "data", "ready"}
    assert set(shim_full._optional_signals.keys()) == {"ready"}


def test_bus_immutability_prevents_forgot_value_footgun() -> None:
    bus = StreamBus.from_interface(_make_stream_scope())
    with pytest.raises(AttributeError, match=r"did you mean 'bus\.valid\.value = 1'"):
        bus.valid = 1  # type: ignore[misc,assignment]  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError, match="immutable"):
        del bus.valid  # ty: ignore[invalid-assignment]


def test_optional_sub_bus_raises_on_partially_wired_rtl() -> None:
    # `rx_valid` exists, but required `rx_data` is missing -> must NOT silently become
    # `rx = None`!
    broken_flat = FakeHierarchyObject(
        "broken_if",
        {
            "tx_valid": FakeLogicObject("tx_valid"),
            "tx_data": FakeLogicArrayObject("tx_data", 8),
            "rx_valid": FakeLogicObject("rx_valid"),
        },
    )
    with pytest.raises(SignalNotFoundError, match=r"StreamBus\.data"):
        DualBus.from_interface(broken_flat)

    # Dedicated child scope `rx` exists, missing `data` -> must also raise!
    broken_nested = FakeHierarchyObject(
        "nested_if",
        {
            "tx": _make_stream_scope(),
            "rx": FakeHierarchyObject("rx", {"valid": FakeLogicObject("valid")}),
        },
    )
    with pytest.raises(SignalNotFoundError, match=r"StreamBus\.data"):
        DualBus.from_interface(broken_nested)


def test_pep681_default_vs_optional_and_field_ordering() -> None:
    class NullableNoDefaultBus(Bus):
        valid: LogicObject
        ready: LogicObject | None

    v = FakeLogicObject("valid")
    # Direct constructor requires `ready` (matching PEP 681 / mypy), while resolver
    # still binds missing optional RTL signal to None!
    with pytest.raises(TypeError, match="missing required signal argument: 'ready'"):
        NullableNoDefaultBus(valid=v)  # type: ignore[call-arg]  # ty: ignore[missing-argument]
    b_direct = NullableNoDefaultBus(valid=v, ready=None)
    assert b_direct.ready is None
    b_resolved = NullableNoDefaultBus.from_interface(
        FakeHierarchyObject("dut", {"valid": v})
    )
    assert b_resolved.ready is None

    # Subclassing with a required field after a defaulted field works cleanly under
    # Option A (`kw_only_default=True`), while positional args are rejected.
    class ExtendedRequiredBus(StreamBus):
        must_have: LogicObject

    d = FakeLogicArrayObject("data", width=16)
    mh = FakeLogicObject("must_have")
    ext_req = ExtendedRequiredBus(valid=v, data=d, must_have=mh)
    assert ext_req.must_have is mh
    assert ext_req.ready is None
    with pytest.raises(TypeError, match="positional"):
        StreamBus(  # type: ignore[call-arg]  # ty: ignore[missing-argument]
            v,  # ty: ignore[too-many-positional-arguments]
            d,
        )


def test_negative_sv_indices_and_from_interface_map() -> None:
    elems = {
        idx: FakeHierarchyObject(
            f"lanes[{idx}]",
            {
                "valid": FakeLogicObject("valid"),
                "data": FakeLogicArrayObject("data", 8),
            },
        )
        for idx in (-1, 0, 1)
    }
    arr = FakeHierarchyArrayObject("lanes", elems, hdl_range=Range(-1, "to", 1))
    bus_map = StreamBus.from_interface_map(arr)
    assert set(bus_map.keys()) == {-1, 0, 1}
    assert bus_map[-1].valid is elems[-1]["valid"]

    # Negative index in dotted path mapping
    dut = FakeHierarchyObject("dut", {"lanes": arr})
    mapped = StreamBus.from_mapping(
        dut, {"valid": "lanes[-1].valid", "data": "lanes[-1].data"}
    )
    assert mapped.valid is elems[-1]["valid"]


def test_mypy_rejects_invalid_bus_attribute_statically(tmp_path: Path) -> None:
    """Negative typing test confirming mypy catches nonexistent signal access."""
    bad_file = tmp_path / "bad_bus_usage.py"
    bad_file.write_text(
        """
from cocotb.handle import HierarchyObject, LogicObject
from cocotb_bfm import Bus

class SmallBus(Bus):
    valid: LogicObject

def check(dut: HierarchyObject) -> None:
    b = SmallBus.from_interface(dut)
    _ = b.nonexistent_signal
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", str(bad_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert '"SmallBus" has no attribute "nonexistent_signal"' in proc.stdout


def test_bus_inheritance_with_required_fields_and_mypy_default_type_safety(
    tmp_path: Path,
) -> None:
    """Option A: Bus direct construction is keyword-only, subclassing a Bus with
    optional signals to add required signals works at runtime and in mypy --strict,
    and ``signal(default=None)`` without ``| None`` fails both at runtime and in mypy.
    """

    class AxisWithRequiredUserBus(StreamBus):
        # Required signal added AFTER StreamBus's optional `ready` / `last`!
        tuser: LogicArrayObject = signal(width=4)

    v = FakeLogicObject("valid")
    d = FakeLogicArrayObject("data", width=16)
    u = FakeLogicArrayObject("tuser", width=4)

    ext = AxisWithRequiredUserBus(valid=v, data=d, tuser=u)
    assert ext.tuser is u
    assert ext.ready is None

    # Positional arguments are rejected cleanly by keyword-only Bus.__init__.
    with pytest.raises(TypeError, match="positional"):
        StreamBus(  # type: ignore[call-arg]  # ty: ignore[missing-argument]
            v,  # ty: ignore[too-many-positional-arguments]
            d,
        )

    # Invalid signal width parameters fail immediately at declaration time.
    with pytest.raises(ValueError, match="width must be >= 1"):
        signal(width=0)
    with pytest.raises(ValueError, match=r"min_width.*cannot exceed max_width"):
        signal(min_width=32, max_width=8)

    # Forgetting `| None` with `default=None` is rejected at runtime...
    with pytest.raises(BusBindingError, match="nullable type annotation"):

        class MissingOptionalUnionBus(Bus):
            ready: LogicObject = signal(  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
                default=None
            )

    # ...and statically by `mypy --strict`!
    probe = tmp_path / "mypy_signal_default_check.py"
    probe.write_text(
        "from cocotb.handle import LogicArrayObject, LogicObject\n"
        "from cocotb_bfm import Bus, signal\n"
        "class BaseB(Bus):\n"
        "    valid: LogicObject\n"
        "    ready: LogicObject | None = signal(default=None)\n"
        "class SubGood(BaseB):\n"
        "    user: LogicArrayObject = signal(width=4)\n"
        "class SubBad(Bus):\n"
        "    ready: LogicObject = signal(default=None)\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", str(probe)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "SubBad" in proc.stdout or ":9: error:" in proc.stdout
    assert "Incompatible types in assignment" in proc.stdout


def test_partial_nested_sub_bus_overrides_and_regex_sub_bus() -> None:
    """Partial ``overrides`` on a nested ``sub_bus`` must preserve the base resolver
    for all non-overridden signals (both in ``from_interface`` and ``from_prefix``),
    and ``from_regex`` must resolve nested sub-buses.
    """
    # 1. Partial override inside a nested SV interface sub-bus
    nested_dut = FakeHierarchyObject(
        "dut",
        {
            "tx": FakeHierarchyObject(
                "tx",
                {
                    "valid": FakeLogicObject("valid"),
                    "weird_data": FakeLogicArrayObject("weird_data", width=16),
                    "ready": FakeLogicObject("ready"),
                },
            )
        },
    )
    bound_if = DualBus.from_interface(
        nested_dut,
        overrides={"tx": {"data": "weird_data"}},
    )
    assert bound_if.tx.valid is nested_dut["tx"]["valid"]
    assert bound_if.tx.data is nested_dut["tx"]["weird_data"]
    assert bound_if.tx.ready is nested_dut["tx"]["ready"]
    assert bound_if.rx is None

    # 2. Partial override inside a flat prefixed sub-bus
    flat_dut = FakeHierarchyObject(
        "dut",
        {
            "m_tx_valid": FakeLogicObject("m_tx_valid"),
            "custom_tx_data": FakeLogicArrayObject("custom_tx_data", width=16),
        },
    )
    bound_pref = DualBus.from_prefix(
        flat_dut,
        "m",
        overrides={"tx": {"data": "custom_tx_data"}},
    )
    assert bound_pref.tx.valid is flat_dut["m_tx_valid"]
    assert bound_pref.tx.data is flat_dut["custom_tx_data"]

    # 3. `from_regex` on a hierarchical Bus with `sub_bus()`
    regex_dut = FakeHierarchyObject(
        "dut",
        {
            "p0_tx_valid_o": FakeLogicObject("p0_tx_valid_o"),
            "p0_tx_data_o": FakeLogicArrayObject("p0_tx_data_o", width=16),
        },
    )
    bound_re = DualBus.from_regex(regex_dut, r"p0_(?P<signal>\w+)_[io]")
    assert bound_re.tx.valid is regex_dut["p0_tx_valid_o"]
    assert bound_re.tx.data is regex_dut["p0_tx_data_o"]
    assert bound_re.rx is None


def test_legacy_bus_shim_capture_sample_hierarchical_and_no_cocotb_bus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LegacyBusShim must support capture(), sample(strict=True) with entity=None,
    hierarchical sub-buses, and environments where ``cocotb-bus`` is not installed.
    """
    import importlib

    import cocotb_bfm.compat.adapters as adapters_mod

    # 1. Works with entity=None for capture() and sample(strict=True)
    bus = StreamBus.from_interface(_make_stream_scope(with_ready=True))
    bus.valid.value = 1
    bus.data.value = 0x55
    shim = as_legacy_bus(bus, name="axis")

    cap = shim.capture()
    assert int(cap.valid) == 1
    assert cap["data"].to_unsigned() == 0x55
    with pytest.raises(RuntimeError):
        cap.valid = 0

    class PartialTarget:
        valid: Any = 0
        data: Any = 0

    target = PartialTarget()
    shim.sample(target, strict=False)
    assert int(target.valid) == 1
    with pytest.raises(AttributeError, match="ready"):
        shim.sample(target, strict=True)

    # 2. Hierarchical Bus populates flattened `_signals` and nested shims
    dual = DualBus(tx=bus)
    dual_shim = as_legacy_bus(dual, name="dual")
    assert "tx_valid" in dual_shim._signals
    assert "tx_data" in dual_shim._signals
    assert dual_shim.tx.valid is bus.valid
    assert not hasattr(dual_shim, "rx")

    # 3. Identical capture()/sample()/drive() behavior when `cocotb_bus` is absent!
    monkeypatch.setitem(sys.modules, "cocotb_bus", None)
    monkeypatch.setitem(sys.modules, "cocotb_bus.bus", None)
    monkeypatch.setitem(sys.modules, "cocotb_bus.monitors", None)
    try:
        importlib.reload(adapters_mod)
        standalone_shim = adapters_mod.as_legacy_bus(bus, name="standalone")
        assert int(standalone_shim.capture().valid) == 1
        t2 = PartialTarget()
        standalone_shim.sample(t2, strict=False)
        assert t2.data.to_unsigned() == 0x55
    finally:
        monkeypatch.undo()
        importlib.reload(adapters_mod)
