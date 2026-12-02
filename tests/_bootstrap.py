"""让 ``tests/`` 能在「仓库根目录就是节点包」的布局下 import 模块。

ComfyUI 把 ``custom_nodes/<repo>/`` 当作一个包加载，所以模块内部写的是相对导入
（``from . import media``）。单测直接跑在仓库根目录时没有这层包上下文，
``import ports`` 会因为 "attempted relative import with no known parent package" 失败。

这里用 importlib 造一个同名包，把仓库根目录当包目录挂进 ``sys.modules``，
于是 ``from comfyui_mcp_bridge.ports import ...`` 在测试里也能正常工作——
和 ComfyUI 运行时的加载方式一致，不必为了测试改生产代码的导入风格。
"""

from __future__ import annotations

import importlib.util
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PKG = "comfyui_mcp_bridge"


def install() -> str:
    if PKG in sys.modules:
        return PKG
    spec = importlib.util.spec_from_file_location(
        PKG,
        os.path.join(ROOT, "__init__.py"),
        submodule_search_locations=[ROOT],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法为 {ROOT} 建立包上下文")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = module
    spec.loader.exec_module(module)
    return PKG
