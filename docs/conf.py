"""Sphinx configuration for ``cocotb-bfm`` documentation."""

from __future__ import annotations

import os

import cocotb_bfm

project = "cocotb-bfm"
author = "cocotb-bfm contributors"
copyright = "2026, cocotb-bfm contributors"
release = cocotb_bfm.__version__
version = cocotb_bfm.__version__
docs_version = os.environ.get("COCOTB_BFM_DOCS_VERSION", release)

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
]

source_suffix = {
    ".rst": "restructuredtext",
    ".md": "markdown",
}

root_doc = "index"
exclude_patterns = ["_build", "_scripts", "Thumbs.db", ".DS_Store"]
templates_path = ["_templates"]

# Napoleon settings (Google-style docstrings)
napoleon_google_docstring = True
napoleon_numpy_docstring = False
napoleon_include_init_with_doc = True
napoleon_attr_annotations = True

# Autodoc settings
autodoc_member_order = "bysource"
autodoc_typehints = "description"
autodoc_default_options = {
    "members": True,
    "show-inheritance": True,
}

# Theme & multi-version switcher assets
html_theme = "furo"
html_title = f"cocotb-bfm ({docs_version})"
html_static_path = ["_static"]
html_css_files = ["version-switcher.css"]
html_js_files = ["version-switcher.js"]
html_context = {
    "current_version": docs_version,
}
html_theme_options = {
    "source_repository": "https://github.com/jonahfoley/cocotb-bfm/",
    "source_branch": (docs_version if docs_version.startswith("v") else "main"),
    "source_directory": "docs/",
}
html_sidebars = {
    "**": [
        "sidebar/brand.html",
        "sidebar/version-selector.html",
        "sidebar/search.html",
        "sidebar/scroll-start.html",
        "sidebar/navigation.html",
        "sidebar/scroll-end.html",
        "sidebar/variant-selector.html",
    ]
}
