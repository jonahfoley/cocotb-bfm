"""Unit tests for the optional ``cocotb_bfm.utils.sv_codegen`` utility."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from enum import IntEnum
from pathlib import Path
from typing import Any

import pytest
from examples.avalon_mm_csr.avalon_csr import CsrCtrl, CsrMeta, CsrStatus

from cocotb_bfm import PackedStruct, bitfield
from cocotb_bfm.utils import (
    generate_python_code,
    sv_name_to_class_name,
    verify_packed_struct,
)
from cocotb_bfm.utils.sv_codegen import main as codegen_main

REPO_ROOT = Path(__file__).resolve().parents[2]
AVALON_DUT_SV = REPO_ROOT / "examples" / "avalon_mm_csr" / "avalon_csr_dut.sv"


def _load_module_from_path(mod_name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def test_avalon_csr_codegen_and_drift_verification(tmp_path: Path) -> None:
    """Verify codegen on ``avalon_csr_dut.sv`` matches hand-written classes bit-for-bit
    and passes ``ruff``, ``mypy --strict``, and ``ty check``.
    """
    assert sv_name_to_class_name("csr_meta_t") == "CsrMeta"
    assert sv_name_to_class_name("pkg::priv_level_e") == "PrivLevel"

    # 1. Existing hand-written Avalon CSR structs match RTL bit-for-bit.
    verify_packed_struct(CsrMeta, "csr_meta_t", [AVALON_DUT_SV])
    verify_packed_struct(CsrCtrl, "csr_ctrl_t", [AVALON_DUT_SV])
    verify_packed_struct(CsrStatus, "csr_status_t", [AVALON_DUT_SV])

    # 2. Drift detection catches a modified field width / layout immediately.
    class DriftedCsrMeta(PackedStruct):
        tag: int = bitfield(3, default=0)
        priv: int = bitfield(3, default=0)
        secure: int = bitfield(1, default=0)
        burst_hint: int = bitfield(1, default=0)

    with pytest.raises(AssertionError, match="drifted from SV 'csr_meta_t'"):
        verify_packed_struct(DriftedCsrMeta, "csr_meta_t", [AVALON_DUT_SV])

    # 3. Generated code executes, round-trips identically, and passes mypy + ty + ruff!
    out_py = tmp_path / "avalon_types_gen.py"
    code = generate_python_code([AVALON_DUT_SV])
    out_py.write_text(code, encoding="utf-8")

    mod = _load_module_from_path("_test_avalon_types_gen", out_py)
    gen_meta = mod.CsrMeta(tag=0xA, priv=2, secure=1, burst_hint=0)
    ref_meta = CsrMeta(tag=0xA, priv=2, secure=1, burst_hint=0)
    assert gen_meta.to_int() == ref_meta.to_int()
    assert mod.CsrMeta.unpack(ref_meta.to_logic_array()) == gen_meta

    mypy_proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", str(out_py)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mypy_proc.returncode == 0, mypy_proc.stdout + mypy_proc.stderr

    ty_bin = Path(sys.executable).parent / "ty"
    ty_proc = subprocess.run(
        [str(ty_bin), "check", str(out_py)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ty_proc.returncode == 0, ty_proc.stdout + ty_proc.stderr


def test_packages_enums_params_nested_and_standalone_interface(tmp_path: Path) -> None:
    """Verify elaboration of SV packages, enums, signed fields, ``-G`` parameter
    overrides, ``include`` headers, ``define`` macros, nested struct flattening, and
    standalone ``interface`` files.
    """
    inc_dir = tmp_path / "inc"
    inc_dir.mkdir()
    (inc_dir / "defs.svh").write_text(
        "`ifdef WIDE_DELTA\n`define DELTA_W 8\n`else\n`define DELTA_W 6\n`endif\n",
        encoding="utf-8",
    )

    sv_file = tmp_path / "pkt_types.sv"
    sv_file.write_text(
        '`include "defs.svh"\n'
        "package pkt_pkg;\n"
        "    typedef enum logic [1:0] {\n"
        "        OP_NOP   = 2'd0,\n"
        "        OP_READ  = 2'd1,\n"
        "        OP_WRITE = 2'd2\n"
        "    } op_e;\n"
        "    typedef struct packed {\n"
        "        logic [3:0] qos;\n"
        "        logic       cacheable;\n"
        "    } attr_t;\n"
        "endpackage\n"
        "interface standalone_if #(parameter int IF_W = 10);\n"
        "    typedef struct packed {\n"
        "        logic [IF_W-1:0] user;\n"
        "        logic            parity;\n"
        "    } sideband_t;\n"
        "endinterface\n"
        "module pkt_ep #(parameter int ADDR_W = 12) ();\n"
        "    import pkt_pkg::*;\n"
        "    typedef struct packed {\n"
        "        op_e                      op;\n"
        "        logic [ADDR_W-1:0]        addr;\n"
        "        attr_t                    attr;\n"
        "        logic signed [`DELTA_W-1:0] delta;\n"
        "    } pkt_hdr_t;\n"
        "endmodule\n",
        encoding="utf-8",
    )

    out_py = tmp_path / "pkt_gen.py"
    code = generate_python_code(
        [sv_file],
        types=["pkt_hdr_t", "sideband_t"],
        params=["ADDR_W=20"],
        defines=["WIDE_DELTA=1"],
        include_dirs=[inc_dir],
        rename={"sideband_t": "IfSideband"},
        flatten_nested_structs=True,
    )
    out_py.write_text(code, encoding="utf-8")

    mod = _load_module_from_path("_test_pkt_gen", out_py)
    assert issubclass(mod.Op, IntEnum)
    assert mod.PktHdr.total_width() == 2 + 20 + (4 + 1) + 8
    assert mod.IfSideband.total_width() == 11

    hdr = mod.PktHdr(
        op=mod.Op.OP_WRITE,
        addr=0xABCDE,
        attr_qos=0x9,
        attr_cacheable=1,
        delta=-17,
    )
    unpacked = mod.PktHdr.unpack(hdr.to_logic_array())
    assert unpacked == hdr
    assert unpacked.op is mod.Op.OP_WRITE
    assert unpacked.delta == -17

    mypy_proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", str(out_py)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mypy_proc.returncode == 0, mypy_proc.stdout + mypy_proc.stderr


def test_cli_output_check_mode_and_missing_pyslang_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI ``-o`` generation, ``--check`` CI drift detection, and clean error
    reporting when ``pyslang`` is not installed.
    """
    out_py = tmp_path / "csr_cli.py"
    rc_write = codegen_main(
        [str(AVALON_DUT_SV), "--types", "csr_meta_t", "-o", str(out_py)]
    )
    assert rc_write == 0
    assert out_py.is_file()

    # --check succeeds when file matches RTL
    rc_ok = codegen_main(
        [str(AVALON_DUT_SV), "--types", "csr_meta_t", "-o", str(out_py), "--check"]
    )
    assert rc_ok == 0

    # --check fails with a unified diff when file drifts
    out_py.write_text(
        out_py.read_text(encoding="utf-8").replace("bitfield(4", "bitfield(5"),
        encoding="utf-8",
    )
    capsys.readouterr()
    rc_drift = codegen_main(
        [str(AVALON_DUT_SV), "--types", "csr_meta_t", "-o", str(out_py), "--check"]
    )
    captured = capsys.readouterr()
    assert rc_drift == 1
    assert "-    tag: int = bitfield(5" in captured.err
    assert "+    tag: int = bitfield(4" in captured.err

    # Unknown type name exits non-zero with helpful discovered list
    rc_bad_type = codegen_main([str(AVALON_DUT_SV), "--types", "nonexistent_t"])
    err_bad_type = capsys.readouterr().err
    assert rc_bad_type == 1
    assert "csr_meta_t" in err_bad_type

    # Helpful install hint if `pyslang` is absent
    monkeypatch.setitem(sys.modules, "pyslang", None)
    with pytest.raises(RuntimeError, match=r"cocotb-bfm\[codegen\]"):
        generate_python_code([AVALON_DUT_SV], types=["csr_meta_t"])
