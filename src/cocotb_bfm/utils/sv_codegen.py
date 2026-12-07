"""SystemVerilog ``struct packed`` and ``enum`` code generator using ``pyslang``.

This module is an optional offline utility (separate from the core runtime BFM
library) that elaborates SystemVerilog RTL / packages with ``pyslang`` and emits
statically typed :class:`~cocotb_bfm.PackedStruct` and :class:`~enum.IntEnum` classes
that pass ``mypy --strict``, ``ty check``, and IDE autocomplete out of the box.

Install with the ``codegen`` extra::

    pip install "cocotb-bfm[codegen]"
"""

from __future__ import annotations

import argparse
import difflib
import importlib
import keyword
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cocotb_bfm.bus.packed import PackedStruct


@dataclass(frozen=True)
class SvEnumMember:
    """A single member of an elaborated SystemVerilog ``typedef enum``.

    Attributes:
        name: Sanitized Python identifier for the enum member.
        value: Resolved integer constant value.
    """

    name: str
    value: int


@dataclass(frozen=True)
class SvEnumSpec:
    """Elaborated specification of a SystemVerilog ``typedef enum``.

    Attributes:
        sv_name: Original SystemVerilog typedef name (e.g. ``priv_e``).
        class_name: Generated Python :class:`~enum.IntEnum` class name.
        width: Total bit width of the underlying enum base type.
        signed: Whether the underlying enum base type is signed.
        members: Ordered tuple of enum members.
        scope_name: Enclosing SV package/module/interface name, or ``""`` for ``$unit``.
    """

    sv_name: str
    class_name: str
    width: int
    signed: bool
    members: tuple[SvEnumMember, ...]
    scope_name: str = ""

    @property
    def qualified_sv_name(self) -> str:
        """Return ``scope::name`` when scoped, or ``sv_name`` in ``$unit``."""
        if self.scope_name:
            return f"{self.scope_name}::{self.sv_name}"
        return self.sv_name


@dataclass(frozen=True)
class SvStructField:
    """A single MSB-to-LSB bitfield of an elaborated ``typedef struct packed``.

    Attributes:
        name: Sanitized Python identifier for the bitfield.
        width: Bit width of the field.
        msb: Most-significant bit offset within the parent packed struct.
        lsb: Least-significant bit offset within the parent packed struct.
        signed: Whether the field is signed two's-complement.
        enum_sv_name: Referenced ``typedef enum`` name when typed as an enum, else
            ``None``.
        sv_type_desc: Human-readable SV type summary used in docstrings/comments.
    """

    name: str
    width: int
    msb: int
    lsb: int
    signed: bool = False
    enum_sv_name: str | None = None
    sv_type_desc: str = ""


@dataclass(frozen=True)
class SvStructSpec:
    """Elaborated specification of a SystemVerilog ``typedef struct packed``.

    Attributes:
        sv_name: Original SystemVerilog typedef name (e.g. ``csr_meta_t``).
        class_name: Generated Python :class:`~cocotb_bfm.PackedStruct` class name.
        width: Total bit width of the packed struct.
        signed: Whether the overall packed struct is declared ``signed``.
        fields: Fields ordered strictly from MSB to LSB.
        scope_name: Enclosing SV package/module/interface name, or ``""`` for ``$unit``.
    """

    sv_name: str
    class_name: str
    width: int
    signed: bool
    fields: tuple[SvStructField, ...]
    scope_name: str = ""

    @property
    def qualified_sv_name(self) -> str:
        """Return ``scope::name`` when scoped, or ``sv_name`` in ``$unit``."""
        if self.scope_name:
            return f"{self.scope_name}::{self.sv_name}"
        return self.sv_name


@dataclass(frozen=True)
class ExtractedSvTypes:
    """Collection of elaborated SystemVerilog enums and packed structs.

    Attributes:
        enums: Extracted ``typedef enum`` specifications in dependency order.
        structs: Extracted ``typedef struct packed`` specifications.
    """

    enums: tuple[SvEnumSpec, ...]
    structs: tuple[SvStructSpec, ...]


def _load_pyslang() -> Any:
    """Import ``pyslang`` lazily so core ``cocotb-bfm`` stays dependency-free."""
    try:
        return importlib.import_module("pyslang")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "pyslang is required for cocotb_bfm.utils.sv_codegen. "
            "Install it with: pip install 'cocotb-bfm[codegen]'"
        ) from exc


def _sanitize_identifier(name: str) -> str:
    """Convert an SV identifier into a safe non-keyword Python identifier."""
    cleaned = re.sub(r"[^0-9a-zA-Z_]", "_", name)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if keyword.iskeyword(cleaned):
        cleaned = f"{cleaned}_"
    return cleaned


def sv_name_to_class_name(sv_name: str) -> str:
    """Convert a SystemVerilog typedef name into a Python ``PascalCase`` class name.

    Strips conventional ``_t``, ``_s``, or ``_e`` suffixes (e.g. ``csr_meta_t`` ->
    ``CsrMeta``, ``priv_level_e`` -> ``PrivLevel``).

    Args:
        sv_name: SystemVerilog typedef identifier (optionally ``pkg::name``).

    Returns:
        Idiomatic Python ``PascalCase`` class identifier.
    """
    bare = sv_name.split("::")[-1].strip()
    stripped = re.sub(r"_[tTsSeE]$", "", bare)
    if "_" not in stripped and stripped and stripped[0].isupper():
        candidate = stripped
    else:
        parts = [part for part in stripped.split("_") if part]
        candidate = "".join(
            part.capitalize()
            if part.isupper() or part.islower()
            else part[0].upper() + part[1:]
            for part in parts
        )
    return _sanitize_identifier(candidate or "GeneratedType")


def _extract_enum_spec(
    alias_sym: Any,
    enum_type: Any,
    *,
    scope_name: str,
    rename_map: Mapping[str, str],
) -> SvEnumSpec:
    sv_name = str(alias_sym.name)
    qualified = f"{scope_name}::{sv_name}" if scope_name else sv_name
    class_name = (
        rename_map.get(qualified)
        or rename_map.get(sv_name)
        or sv_name_to_class_name(sv_name)
    )
    members: list[SvEnumMember] = []
    for ev in enum_type:
        int_val = int(ev.value.value)
        members.append(
            SvEnumMember(
                name=_sanitize_identifier(str(ev.name)),
                value=int_val,
            )
        )
    return SvEnumSpec(
        sv_name=sv_name,
        class_name=class_name,
        width=int(enum_type.bitWidth),
        signed=bool(enum_type.isSigned),
        members=tuple(members),
        scope_name=scope_name,
    )


def _flatten_struct_fields(
    ast_mod: Any,
    struct_type: Any,
    *,
    base_lsb: int = 0,
    prefix: str = "",
    flatten_nested: bool = False,
) -> list[SvStructField]:
    raw_items: list[Any] = list(struct_type)
    raw_items.sort(key=lambda sym: int(sym.bitOffset), reverse=True)

    result: list[SvStructField] = []
    for field_sym in raw_items:
        field_name = _sanitize_identifier(f"{prefix}{field_sym.name}")
        field_lsb = base_lsb + int(field_sym.bitOffset)
        decl_type = field_sym.type
        canon_type = decl_type.canonicalType
        width = int(decl_type.bitWidth)
        if width <= 0:
            raise ValueError(
                f"Field '{field_sym.name}' resolved to invalid bit width {width}; "
                "ensure parameterized modules/interfaces are elaborated via `top` "
                "or `params`"
            )
        field_msb = field_lsb + width - 1

        if flatten_nested and type(canon_type) is ast_mod.PackedStructType:
            result.extend(
                _flatten_struct_fields(
                    ast_mod,
                    canon_type,
                    base_lsb=field_lsb,
                    prefix=f"{field_name}_",
                    flatten_nested=True,
                )
            )
            continue

        enum_sv_name: str | None = None
        if (
            type(canon_type) is ast_mod.EnumType
            and type(decl_type) is ast_mod.TypeAliasType
        ):
            enum_sv_name = str(decl_type.name)

        result.append(
            SvStructField(
                name=field_name,
                width=width,
                msb=field_msb,
                lsb=field_lsb,
                signed=bool(decl_type.isSigned),
                enum_sv_name=enum_sv_name,
                sv_type_desc=str(decl_type),
            )
        )
    return result


def _extract_struct_spec(
    ast_mod: Any,
    alias_sym: Any,
    struct_type: Any,
    *,
    scope_name: str,
    rename_map: Mapping[str, str],
    flatten_nested: bool,
) -> SvStructSpec:
    sv_name = str(alias_sym.name)
    qualified = f"{scope_name}::{sv_name}" if scope_name else sv_name
    class_name = (
        rename_map.get(qualified)
        or rename_map.get(sv_name)
        or sv_name_to_class_name(sv_name)
    )
    total_width = int(struct_type.bitWidth)
    fields = _flatten_struct_fields(
        ast_mod,
        struct_type,
        flatten_nested=flatten_nested,
    )
    summed = sum(f.width for f in fields)
    if summed != total_width:
        raise ValueError(
            f"Packed struct '{qualified}' total width ({total_width}) does not match "
            f"sum of extracted field widths ({summed})"
        )
    return SvStructSpec(
        sv_name=sv_name,
        class_name=class_name,
        width=total_width,
        signed=bool(struct_type.isSigned),
        fields=tuple(fields),
        scope_name=scope_name,
    )


def _format_slang_errors(pyslang: Any, sm: Any, diags: Sequence[Any]) -> str:
    engine = pyslang.DiagnosticEngine(sm)
    client = pyslang.TextDiagnosticClient()
    engine.addClient(client)
    for diag in diags:
        engine.issue(diag)
    return str(client.getString()).strip()


def _build_compilation(
    pyslang: Any,
    sources: Sequence[str | Path],
    *,
    top: str | None,
    params: Sequence[str],
    defines: Sequence[str],
    include_dirs: Sequence[str | Path],
) -> tuple[Any, Any]:
    if not sources:
        raise ValueError("At least one SystemVerilog source file is required")

    ast_mod = pyslang.ast
    parsing_mod = pyslang.parsing
    syntax_mod = pyslang.syntax

    sm = pyslang.SourceManager()
    for inc in include_dirs:
        sm.addUserDirectories(str(inc))

    pp_opts = parsing_mod.PreprocessorOptions()
    if defines:
        pp_opts.predefines = list(defines)

    comp_opts = ast_mod.CompilationOptions()
    comp_opts.flags = (
        ast_mod.CompilationFlags.AllowTopLevelIfacePorts
        | ast_mod.CompilationFlags.IgnoreUnknownModules
    )
    if top is not None:
        comp_opts.topModules = [top]
    if params:
        comp_opts.paramOverrides = list(params)

    bag = pyslang.Bag([pp_opts, comp_opts])
    trees: list[Any] = []
    for src in sources:
        src_path = Path(src)
        if not src_path.is_file():
            raise FileNotFoundError(f"SystemVerilog source file not found: {src_path}")
        trees.append(syntax_mod.SyntaxTree.fromFile(str(src_path), sm, options=bag))

    comp = ast_mod.Compilation(bag)
    for tree in trees:
        comp.addSyntaxTree(tree)

    # Standalone `interface` definitions are not elaborated by SystemVerilog unless
    # instantiated inside a module; synthesize a tiny wrapper if needed.
    if top is None:
        uninst_ifaces = [
            str(defn.name)
            for defn in comp.getDefinitions()
            if defn.definitionKind == ast_mod.DefinitionKind.Interface
            and int(defn.instanceCount) == 0
        ]
        if uninst_ifaces:
            inst_lines = "\n".join(
                f"    {if_name} __u_{idx}();"
                for idx, if_name in enumerate(uninst_ifaces)
            )
            wrapper_sv = f"module __cocotb_bfm_iface_elab;\n{inst_lines}\nendmodule\n"
            wrapper_tree = syntax_mod.SyntaxTree.fromText(
                wrapper_sv,
                sm,
                name="__cocotb_bfm_iface_elab.sv",
                options=bag,
            )
            comp = ast_mod.Compilation(bag)
            for tree in trees:
                comp.addSyntaxTree(tree)
            comp.addSyntaxTree(wrapper_tree)

    error_diags = [d for d in comp.getAllDiagnostics() if d.isError()]
    if error_diags:
        formatted = _format_slang_errors(pyslang, sm, error_diags)
        raise ValueError(f"SystemVerilog compilation failed:\n{formatted}")

    return comp, ast_mod


def extract_sv_types(
    sources: Sequence[str | Path],
    *,
    types: Sequence[str] | None = None,
    top: str | None = None,
    params: Sequence[str] = (),
    defines: Sequence[str] = (),
    include_dirs: Sequence[str | Path] = (),
    rename: Mapping[str, str] | None = None,
    flatten_nested_structs: bool = False,
) -> ExtractedSvTypes:
    """Elaborate SystemVerilog sources with ``pyslang`` and extract packed types.

    Args:
        sources: Paths to ``.sv`` / ``.svh`` files to compile together.
        types: Optional list of SV typedef names (e.g. ``["csr_meta_t"]`` or
            ``["my_pkg::hdr_t"]``) to extract. When ``None``, all discovered
            ``typedef struct packed`` and ``typedef enum`` definitions are returned.
        top: Optional top-level module name for elaboration.
        params: Optional parameter overrides (e.g. ``["DATA_W=64"]``).
        defines: Optional preprocessor macro defines (e.g. ``["SYNTH=1"]``).
        include_dirs: Optional ``include`` search directories.
        rename: Optional mapping from SV typedef name to desired Python class name.
        flatten_nested_structs: When ``True``, nested ``struct packed`` fields are
            expanded into ``<outer>_<inner>`` leaf bitfields.

    Returns:
        An :class:`ExtractedSvTypes` bundle with ordered ``enums`` and ``structs``.
    """
    pyslang = _load_pyslang()
    rename_map: Mapping[str, str] = rename or {}
    comp, ast_mod = _build_compilation(
        pyslang,
        sources,
        top=top,
        params=params,
        defines=defines,
        include_dirs=include_dirs,
    )

    discovered_enums: dict[str, SvEnumSpec] = {}
    discovered_structs: dict[str, SvStructSpec] = {}
    short_name_index: dict[str, list[str]] = {}

    def _register(key: str, short_name: str) -> None:
        bucket = short_name_index.setdefault(short_name, [])
        if key not in bucket:
            bucket.append(key)

    def _scan_scope(scope: Any, scope_name: str) -> None:
        for member in scope:
            match member:
                case _ if type(member) is ast_mod.TypeAliasType:
                    canon = member.canonicalType
                    sv_name = str(member.name)
                    key = f"{scope_name}::{sv_name}" if scope_name else sv_name
                    if type(canon) is ast_mod.EnumType and key not in discovered_enums:
                        discovered_enums[key] = _extract_enum_spec(
                            member,
                            canon,
                            scope_name=scope_name,
                            rename_map=rename_map,
                        )
                        _register(key, sv_name)
                    elif (
                        type(canon) is ast_mod.PackedStructType
                        and key not in discovered_structs
                    ):
                        discovered_structs[key] = _extract_struct_spec(
                            ast_mod,
                            member,
                            canon,
                            scope_name=scope_name,
                            rename_map=rename_map,
                            flatten_nested=flatten_nested_structs,
                        )
                        _register(key, sv_name)
                case _ if type(member) is ast_mod.InstanceSymbol:
                    body = member.body
                    if not bool(body.isUninstantiated):
                        defn_name = str(member.definition.name)
                        if defn_name != "__cocotb_bfm_iface_elab":
                            _scan_scope(body, defn_name)
                        else:
                            _scan_scope(body, "")

    for cu in comp.getCompilationUnits():
        _scan_scope(cu, "")

    for pkg in comp.getPackages():
        pkg_name = str(pkg.name)
        if pkg_name != "std":
            _scan_scope(pkg, pkg_name)

    for top_inst in comp.getRoot().topInstances:
        body = top_inst.body
        if not bool(body.isUninstantiated):
            defn_name = str(top_inst.definition.name)
            _scan_scope(
                body,
                "" if defn_name == "__cocotb_bfm_iface_elab" else defn_name,
            )

    if types is None:
        return ExtractedSvTypes(
            enums=tuple(discovered_enums.values()),
            structs=tuple(discovered_structs.values()),
        )

    selected_enum_keys: list[str] = []
    selected_struct_keys: list[str] = []

    def _resolve_key(requested: str) -> str:
        if requested in discovered_structs or requested in discovered_enums:
            return requested
        matches = short_name_index.get(requested, [])
        if not matches:
            available = sorted([*discovered_structs.keys(), *discovered_enums.keys()])
            avail_str = ", ".join(available) if available else "<none>"
            raise LookupError(
                f"SystemVerilog typedef '{requested}' was not found (or is not a "
                f"packed struct / enum). Discovered types: {avail_str}"
            )
        if len(matches) > 1:
            raise LookupError(
                f"Ambiguous typedef '{requested}' found in multiple scopes: "
                f"{', '.join(matches)}. Specify a qualified name like '{matches[0]}'."
            )
        return matches[0]

    for req in types:
        key = _resolve_key(req)
        if key in discovered_enums and key not in selected_enum_keys:
            selected_enum_keys.append(key)
        if key in discovered_structs and key not in selected_struct_keys:
            selected_struct_keys.append(key)
            struct_spec = discovered_structs[key]
            for fld in struct_spec.fields:
                if fld.enum_sv_name is not None:
                    scoped_candidate = (
                        f"{struct_spec.scope_name}::{fld.enum_sv_name}"
                        if struct_spec.scope_name
                        else fld.enum_sv_name
                    )
                    if scoped_candidate in discovered_enums:
                        enum_key = scoped_candidate
                    else:
                        enum_key = _resolve_key(fld.enum_sv_name)
                    if enum_key not in selected_enum_keys:
                        selected_enum_keys.append(enum_key)

    return ExtractedSvTypes(
        enums=tuple(discovered_enums[k] for k in selected_enum_keys),
        structs=tuple(discovered_structs[k] for k in selected_struct_keys),
    )


def render_python_types(
    extracted: ExtractedSvTypes,
    *,
    source_labels: Sequence[str] = (),
    header_comment: bool = True,
) -> str:
    """Render :class:`ExtractedSvTypes` into statically typed Python source code.

    Args:
        extracted: Extracted enum and packed struct specifications.
        source_labels: Optional source filenames recorded in the generated file header.
        header_comment: Whether to prepend a ``DO NOT EDIT`` provenance banner.

    Returns:
        Formatted Python module source string ready to write to disk.
    """
    lines: list[str] = []
    if header_comment:
        if source_labels:
            joined = ", ".join(source_labels)
            lines.append(f"# Auto-generated by cocotb-bfm-codegen from: {joined}")
        else:
            lines.append("# Auto-generated by cocotb-bfm-codegen")
        lines.append("# DO NOT EDIT MANUALLY.")
        lines.append("")

    lines.append("from __future__ import annotations")
    if extracted.enums or extracted.structs:
        lines.append("")
    if extracted.enums:
        lines.append("from enum import IntEnum")
    if extracted.enums and extracted.structs:
        lines.append("")
    if extracted.structs:
        lines.append("from cocotb_bfm import PackedStruct, bitfield")

    enum_by_sv_name: dict[str, SvEnumSpec] = {}
    for enum_spec in extracted.enums:
        enum_by_sv_name[enum_spec.qualified_sv_name] = enum_spec
        enum_by_sv_name.setdefault(enum_spec.sv_name, enum_spec)

    for enum_spec in extracted.enums:
        lines.extend(["", ""])
        lines.append(f"class {enum_spec.class_name}(IntEnum):")
        lines.append(
            f'    """Matches SystemVerilog ``{enum_spec.qualified_sv_name}`` '
            f'({enum_spec.width} bits)."""'
        )
        lines.append("")
        if not enum_spec.members:
            lines.append("    pass")
        else:
            for member in enum_spec.members:
                lines.append(f"    {member.name} = {member.value}")

    for struct_spec in extracted.structs:
        lines.extend(["", ""])
        lines.append(f"class {struct_spec.class_name}(PackedStruct):")
        lines.append(
            f'    """Matches SystemVerilog ``{struct_spec.qualified_sv_name}`` '
            f"({struct_spec.width} bits)."
        )
        lines.append("")
        lines.append("    Bit layout (MSB -> LSB):")
        for fld in struct_spec.fields:
            slice_str = (
                f"[{fld.msb}]" if fld.msb == fld.lsb else f"[{fld.msb}:{fld.lsb}]"
            )
            signed_tag = " (signed)" if fld.signed else ""
            lines.append(f"        {slice_str} {fld.name}{signed_tag}")
        lines.append('    """')
        lines.append("")

        for fld in struct_spec.fields:
            scoped_enum_key = (
                f"{struct_spec.scope_name}::{fld.enum_sv_name}"
                if struct_spec.scope_name and fld.enum_sv_name
                else (fld.enum_sv_name or "")
            )
            enum_target = enum_by_sv_name.get(scoped_enum_key) or (
                enum_by_sv_name.get(fld.enum_sv_name) if fld.enum_sv_name else None
            )
            args: list[str] = [str(fld.width)]
            if fld.signed:
                args.append("signed=True")
            if enum_target is not None and enum_target.members:
                ann = enum_target.class_name
                first_member = enum_target.members[0].name
                args.append(f"enum={enum_target.class_name}")
                args.append(f"default={enum_target.class_name}.{first_member}")
            else:
                ann = "int"
                args.append("default=0")
            arg_str = ", ".join(args)
            stmt = f"    {fld.name}: {ann} = bitfield({arg_str})"
            if len(stmt) <= 88:
                lines.append(stmt)
            else:
                lines.append(f"    {fld.name}: {ann} = bitfield(")
                for arg in args:
                    lines.append(f"        {arg},")
                lines.append("    )")

    lines.append("")
    return "\n".join(lines)


def generate_python_code(
    sources: Sequence[str | Path],
    *,
    types: Sequence[str] | None = None,
    top: str | None = None,
    params: Sequence[str] = (),
    defines: Sequence[str] = (),
    include_dirs: Sequence[str | Path] = (),
    rename: Mapping[str, str] | None = None,
    flatten_nested_structs: bool = False,
    header_comment: bool = True,
) -> str:
    """Elaborate SystemVerilog sources and return generated Python module code.

    Args:
        sources: Paths to ``.sv`` / ``.svh`` files to compile together.
        types: Optional list of SV typedef names to generate (default: all).
        top: Optional top-level module name for elaboration.
        params: Optional parameter overrides (e.g. ``["DATA_W=64"]``).
        defines: Optional preprocessor macro defines.
        include_dirs: Optional ``include`` search directories.
        rename: Optional mapping from SV typedef name to Python class name.
        flatten_nested_structs: Expand nested ``struct packed`` fields when ``True``.
        header_comment: Include provenance header comment when ``True``.

    Returns:
        Statically typed Python source string defining ``IntEnum`` and
        ``PackedStruct`` subclasses.
    """
    extracted = extract_sv_types(
        sources,
        types=types,
        top=top,
        params=params,
        defines=defines,
        include_dirs=include_dirs,
        rename=rename,
        flatten_nested_structs=flatten_nested_structs,
    )
    labels = [Path(src).name for src in sources]
    return render_python_types(
        extracted,
        source_labels=labels,
        header_comment=header_comment,
    )


def verify_packed_struct(
    struct_cls: type[PackedStruct],
    sv_type_name: str,
    sources: Sequence[str | Path],
    *,
    top: str | None = None,
    params: Sequence[str] = (),
    defines: Sequence[str] = (),
    include_dirs: Sequence[str | Path] = (),
    flatten_nested_structs: bool = False,
) -> None:
    """Assert that a Python :class:`~cocotb_bfm.PackedStruct` matches RTL bit-for-bit.

    Useful in unit tests or CI to ensure hand-written or checked-in ``PackedStruct``
    classes never drift from the SystemVerilog ``typedef struct packed`` definition.

    Args:
        struct_cls: The Python :class:`~cocotb_bfm.PackedStruct` subclass to check.
        sv_type_name: Name of the SystemVerilog ``typedef struct packed`` (e.g.
            ``"csr_meta_t"`` or ``"my_pkg::csr_meta_t"``).
        sources: Paths to ``.sv`` / ``.svh`` files containing ``sv_type_name``.
        top: Optional top-level module name for elaboration.
        params: Optional parameter overrides.
        defines: Optional preprocessor macro defines.
        include_dirs: Optional ``include`` search directories.
        flatten_nested_structs: Match against flattened nested struct fields if
            ``True``.

    Raises:
        AssertionError: If total width, field names, bit slices, or signedness differ.
    """
    extracted = extract_sv_types(
        sources,
        types=[sv_type_name],
        top=top,
        params=params,
        defines=defines,
        include_dirs=include_dirs,
        flatten_nested_structs=flatten_nested_structs,
    )
    if not extracted.structs:
        raise AssertionError(
            f"'{sv_type_name}' resolved to an enum, not a packed struct"
        )
    sv_spec = extracted.structs[0]
    py_width = struct_cls.total_width()
    if py_width != sv_spec.width:
        raise AssertionError(
            f"{struct_cls.__name__} total_width ({py_width}) != SV "
            f"'{sv_spec.qualified_sv_name}' width ({sv_spec.width})"
        )

    py_fields = [
        (bf.name, bf.msb, bf.lsb, bf.width, bf.signed) for bf in struct_cls.bitfields()
    ]
    sv_fields = [
        (sf.name, sf.msb, sf.lsb, sf.width, sf.signed) for sf in sv_spec.fields
    ]
    if py_fields != sv_fields:
        raise AssertionError(
            f"{struct_cls.__name__} bit layout drifted from SV "
            f"'{sv_spec.qualified_sv_name}':\n"
            f"  Python : {py_fields}\n"
            f"  RTL    : {sv_fields}"
        )


def _parse_rename_pairs(pairs: Sequence[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(
                f"Invalid --rename '{item}'; expected 'sv_type_name=PythonClassName'"
            )
        sv_key, py_val = item.split("=", 1)
        mapping[sv_key.strip()] = py_val.strip()
    return mapping


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cocotb-bfm-codegen",
        description=(
            "Generate statically typed cocotb-bfm PackedStruct and IntEnum classes "
            "from SystemVerilog RTL / packages using pyslang."
        ),
    )
    parser.add_argument(
        "sources",
        nargs="+",
        help="One or more SystemVerilog (.sv / .svh) files to elaborate.",
    )
    parser.add_argument(
        "-t",
        "--types",
        nargs="+",
        default=None,
        help="SV typedef names to extract (default: all packed structs and enums).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .py file path (prints to stdout if omitted).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that --output already matches the generated code (for CI).",
    )
    parser.add_argument(
        "--top",
        default=None,
        help="Optional top-level module name for elaboration.",
    )
    parser.add_argument(
        "-G",
        "--param",
        dest="params",
        action="append",
        default=[],
        metavar="PARAM=VAL",
        help="Override a module/interface parameter (repeatable).",
    )
    parser.add_argument(
        "-D",
        "--define",
        dest="defines",
        action="append",
        default=[],
        metavar="MACRO[=VAL]",
        help="Define a preprocessor macro (repeatable).",
    )
    parser.add_argument(
        "-I",
        "--include-dir",
        dest="include_dirs",
        action="append",
        default=[],
        metavar="DIR",
        help="Add a preprocessor `include search directory (repeatable).",
    )
    parser.add_argument(
        "--rename",
        action="append",
        default=[],
        metavar="SV_NAME=PY_CLASS",
        help="Override generated Python class name for an SV typedef (repeatable).",
    )
    parser.add_argument(
        "--flatten-nested",
        action="store_true",
        help="Flatten nested `struct packed` fields into `<outer>_<inner>` bitfields.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``cocotb-bfm-codegen``.

    Args:
        argv: Optional CLI argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit status (``0`` on success, ``1`` on check mismatch or error).
    """
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.check and args.output is None:
        parser.error("--check requires -o / --output")

    try:
        rename_map = _parse_rename_pairs(args.rename)
        code = generate_python_code(
            args.sources,
            types=args.types,
            top=args.top,
            params=args.params,
            defines=args.defines,
            include_dirs=args.include_dirs,
            rename=rename_map,
            flatten_nested_structs=args.flatten_nested,
        )
    except (FileNotFoundError, LookupError, RuntimeError, ValueError) as exc:
        print(f"cocotb-bfm-codegen: error: {exc}", file=sys.stderr)
        return 1

    out_path: Path | None = args.output
    if out_path is None:
        sys.stdout.write(code)
        return 0

    if args.check:
        if not out_path.is_file():
            print(
                f"cocotb-bfm-codegen: check failed: {out_path} does not exist",
                file=sys.stderr,
            )
            return 1
        existing = out_path.read_text(encoding="utf-8")
        if existing == code:
            return 0
        diff = "".join(
            difflib.unified_diff(
                existing.splitlines(keepends=True),
                code.splitlines(keepends=True),
                fromfile=str(out_path),
                tofile=f"{out_path} (expected from RTL)",
            )
        )
        sys.stderr.write(diff)
        return 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(code, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
