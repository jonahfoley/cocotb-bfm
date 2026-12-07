"""Unit tests for :class:`PackedStruct` and :func:`bitfield`."""

from __future__ import annotations

from enum import IntEnum

import pytest
from cocotb.handle import Immediate
from cocotb.types import LogicArray

from cocotb_bfm import PackedStruct, SignalWidthError, bitfield
from tests.unit.fakes import (
    FakeHierarchyObject,
    FakeLogicArrayObject,
    FakeLogicObject,
)


class PrivLevel(IntEnum):
    USER = 0
    SUPERVISOR = 1
    MACHINE = 3


class SampleMeta(PackedStruct):
    tag: int = bitfield(4)
    offset: int = bitfield(4, signed=True)
    enable: int = bitfield(1, default=1)


class EnumMeta(PackedStruct):
    priv: PrivLevel = bitfield(2, default=PrivLevel.USER)
    valid: int = bitfield(1, default=1)


def test_packed_struct_msb_lsb_layout_and_signed_fields() -> None:
    assert SampleMeta.total_width() == 9
    fields = SampleMeta.bitfields()
    assert [(f.name, f.msb, f.lsb) for f in fields] == [
        ("tag", 8, 5),
        ("offset", 4, 1),
        ("enable", 0, 0),
    ]

    val = SampleMeta(tag=0xA, offset=-3)
    assert val.enable == 1
    # 0b1010_1101_1 = 0x15B
    assert val.to_int() == 0x15B
    arr = val.to_logic_array()
    assert arr == LogicArray("101011011")

    unpacked = SampleMeta.unpack(arr)
    assert unpacked == val
    assert unpacked.tag == 0xA
    assert unpacked.offset == -3
    assert unpacked.enable == 1


def test_packed_struct_range_and_width_validation() -> None:
    with pytest.raises(TypeError, match="missing required bitfield argument: 'offset'"):
        SampleMeta(tag=1)  # type: ignore[call-arg]  # ty: ignore[missing-argument]

    with pytest.raises(ValueError, match="out of range"):
        SampleMeta(tag=16, offset=0)

    with pytest.raises(ValueError, match="out of range"):
        SampleMeta(tag=0, offset=-9)

    with pytest.raises(SignalWidthError, match="expected 9-bit LogicArray, got 8 bits"):
        SampleMeta.unpack(LogicArray("10101010"))


def test_packed_struct_from_handle_flat_and_hierarchical() -> None:
    # Flat vector handle (Verilator PackedObject style)
    flat = FakeLogicArrayObject("meta", width=9)
    meta = SampleMeta(tag=5, offset=-2, enable=0)
    meta.write_handle(flat)
    assert SampleMeta.from_handle(flat) == meta

    # Width mismatch on handle fails loudly
    wrong_width = FakeLogicArrayObject("bad_meta", width=8)
    with pytest.raises(SignalWidthError, match="expected width 9, got 8"):
        meta.write_handle(wrong_width)

    # Hierarchical struct handle (commercial simulator scope style)
    hier = FakeHierarchyObject(
        "meta",
        {
            "tag": FakeLogicArrayObject("tag", width=4),
            "offset": FakeLogicArrayObject("offset", width=4),
            "enable": FakeLogicObject("enable"),
        },
    )
    meta2 = SampleMeta(tag=7, offset=3, enable=1)
    meta2.write_handle(hier, action=Immediate)
    assert isinstance(hier["tag"].last_action, Immediate)
    assert SampleMeta.from_handle(hier) == meta2


def test_packed_struct_immutability_hash_xz_error_and_intenum() -> None:
    m = EnumMeta(priv=PrivLevel.MACHINE, valid=1)
    assert m.priv is PrivLevel.MACHINE
    unpacked = EnumMeta.unpack(m.to_logic_array())
    assert unpacked.priv is PrivLevel.MACHINE
    assert {m: "ok"}[unpacked] == "ok"

    # Immutable after construction (preserving dict/set hash safety!)
    with pytest.raises(AttributeError, match="immutable"):
        m.valid = 0  # type: ignore[misc]  # ty: ignore[invalid-assignment]

    # Clear error naming struct & handle path when X/Z bits are unpacked
    xz_handle = FakeLogicArrayObject("csr_meta", width=3, value="1x0", path="dut.meta")
    with pytest.raises(ValueError, match=r"EnumMeta\.unpack \('dut\.meta'\).*1X0"):
        EnumMeta.from_handle(xz_handle)


def test_packed_struct_override_preserves_bits_and_bus_and_diff_integration() -> None:
    """Subclass field overrides must keep MSB->LSB layout, unpack(int) must reject
    overflow/negative ints, Bus.drive() must accept PackedStruct, and format_diff()
    must emit field-level bitfield diffs.
    """
    from cocotb_bfm import Bus, BusBindingError, Direction, format_diff, signal

    class ParentHdr(PackedStruct):
        msb_tag: int = bitfield(4, default=0)
        lsb_len: int = bitfield(4, default=1)

    class ChildHdr(ParentHdr):
        # Override default on MSB field: must stay at bits [7:4], NOT move to [3:0]!
        msb_tag: int = bitfield(4, default=0xA)

    assert [(b.name, b.msb, b.lsb) for b in ChildHdr.bitfields()] == [
        ("msb_tag", 7, 4),
        ("lsb_len", 3, 0),
    ]
    assert ChildHdr().to_int() == 0xA1
    assert int(ChildHdr()) == 0xA1

    # Non-default bitfield after defaulted bitfield raises BusBindingError (PEP 681).
    with pytest.raises(BusBindingError, match="non-default field cannot follow"):

        class BadOrderStruct(PackedStruct):
            a: int = bitfield(4, default=0)
            b: int = bitfield(4)  # type: ignore[misc]  # ty: ignore[invalid-dataclass-field-order]

    # unpack(int) rejects negative and overflowing integers instead of truncating.
    with pytest.raises(ValueError, match="out of range"):
        ParentHdr.unpack(0x1FF)
    with pytest.raises(ValueError, match="out of range"):
        ParentHdr.unpack(-1)

    # Bus.drive() and Bus.drive_idle() accept PackedStruct values directly.
    class HdrBus(Bus):
        hdr: FakeLogicArrayObject = signal(
            direction=Direction.INITIATOR, width=8, idle_value=ChildHdr()
        )

    hdl = FakeLogicArrayObject("hdr", width=8)
    bus = HdrBus(hdr=hdl)
    bus.drive_idle()
    assert hdl.value.to_unsigned() == 0xA1
    bus.drive({"hdr": ParentHdr(msb_tag=0x3, lsb_len=0xC)})
    assert hdl.value.to_unsigned() == 0x3C

    # format_diff() produces a per-bitfield diff on PackedStruct mismatches.
    diff = format_diff(
        ParentHdr(msb_tag=0x3, lsb_len=0x4),
        ParentHdr(msb_tag=0x3, lsb_len=0x9),
    )
    assert "ParentHdr" in diff
    assert ".lsb_len" in diff
    assert ".msb_tag" not in diff
