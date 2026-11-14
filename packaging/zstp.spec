# PyInstaller 打包配置：zstp 桌面客户端
# 构建：pyinstaller packaging/zstp.spec --clean --noconfirm
# 产物：dist/zstp.app（Mac）/ dist/zstp/（Windows，配合 Inno Setup）

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

import os

ROOT = os.path.dirname(os.path.abspath(SPECPATH))  # 仓库根（spec 位于 packaging/）

block_cipher = None

datas = [
    (os.path.join(ROOT, "zstp_app/static"), "zstp_app/static"),
    (os.path.join(ROOT, "assets"), "assets"),
]
# matplotlib 的 mpl-data（字体/样式）、xhtml2pdf 模板、python-docx 的
# templates/default-header.xml 等数据文件不在包内运行时直接 FileNotFoundError
for pkg in ("matplotlib", "xhtml2pdf", "docx"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

hiddenimports = [
    # 管线模块（worker 子进程 import 用）
    "report_event_impact", "report_langchain_framework", "report_gates",
    "report_renderer", "report_export", "report_charts", "report_graph",
    "report_deep", "report_websearch", "report_llm_client", "event_cluster",
    # uvicorn/fastapi 运行时
    "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
    # 其他易被漏掉的
    "json_repair", "langgraph.checkpoint.sqlite",
]
# xhtml2pdf 触发 reportlab.graphics.barcode 动态导入（code128 等），钩子收不全会运行时崩
hiddenimports += [m for m in collect_submodules("reportlab.graphics.barcode")
                  if not m.startswith("reportlab.graphics.barcode.test")]

a = Analysis(
    [os.path.join(ROOT, "packaging/desktop_entry.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    # 这些包在本机 conda 环境里存在会被 hook 误拖进来（我们用不到），不排除会让包体 >2GB
    excludes=[
        "pytest", "tests", "tkinter",
        "torch", "torchvision", "transformers", "tensorflow", "keras",
        "sklearn", "scipy", "pandas", "sympy", "statsmodels", "patsy",
        "PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy",
        "playwright", "notebook", "jupyterlab", "jupyter_client", "jupyter_core",
        "IPython", "ipykernel", "nbformat", "nbconvert", "mistune",
        "bokeh", "panel", "plotly", "altair", "holoviews", "pyviz_comms",
        "paddle", "cv2", "astropy", "distributed", "dask", "xarray",
        "nltk", "h5py", "tables", "numba", "llvmlite", "pyarrow",
        "intake", "geopandas", "shapely", "skimage", "pywt", "imageio",
        "zmq", "sqlalchemy", "botocore", "boto3", "onnxruntime",
    ],
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="zstp",
    debug=False,
    strip=False,
    upx=False,               # UPX 压缩易触发杀软误报，禁用
    console=False,           # 双击不弹黑窗（Mac .app / Win GUI 子系统）
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe, a.binaries, a.zipfiles, a.datas,
    strip=False, upx=False,
    name="zstp",
)

app = BUNDLE(
    coll,
    name="zstp.app",
    icon=None,
    bundle_identifier="com.zstp.reportstudio",
    info_plist={
        "CFBundleDisplayName": "zstp 报告工作台",
        "CFBundleShortVersionString": "0.1.0",
        "NSHighResolutionCapable": True,
    },
)
