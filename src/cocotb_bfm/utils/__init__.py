"""Optional offline utilities for ``cocotb-bfm``.

Utilities in :mod:`cocotb_bfm.utils` are standalone developer tools and are kept
separate from the core runtime BFM primitives exported at :mod:`cocotb_bfm`.

Available utilities:

- :mod:`cocotb_bfm.utils.sv_codegen`: Ahead-of-time SystemVerilog ``struct packed`` and
  ``enum`` to :class:`~cocotb_bfm.PackedStruct` / :class:`~enum.IntEnum` code generator
  and RTL drift checker powered by ``pyslang`` (install via
  ``pip install 'cocotb-bfm[codegen]'``).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cocotb_bfm.utils.sv_codegen import (
        ExtractedSvTypes,
        SvEnumMember,
        SvEnumSpec,
        SvStructField,
        SvStructSpec,
        extract_sv_types,
        generate_python_code,
        render_python_types,
        sv_name_to_class_name,
        verify_packed_struct,
    )

__all__ = [
    "ExtractedSvTypes",
    "SvEnumMember",
    "SvEnumSpec",
    "SvStructField",
    "SvStructSpec",
    "extract_sv_types",
    "generate_python_code",
    "render_python_types",
    "sv_name_to_class_name",
    "verify_packed_struct",
]


def __getattr__(name: str) -> Any:
    """Lazily load symbols from :mod:`cocotb_bfm.utils.sv_codegen`."""
    if name in __all__:
        mod = importlib.import_module("cocotb_bfm.utils.sv_codegen")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
