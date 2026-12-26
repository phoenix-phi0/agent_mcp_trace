"""在 Windows 上打包成 dist\\流程查看器.exe（build_windows.bat 建好 venv 后调用本脚本）。

中文文件名放在 Python 里传给 PyInstaller，避免 .bat 文件的编码问题。
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXE_NAME = "流程查看器"


def pyinstaller_args():
    sep = ";" if os.name == "nt" else ":"
    return [
        str(HERE / "viewer_app.py"),
        "--name", EXE_NAME,
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--icon", str(HERE / "icon.ico"),
        "--add-data", f"{HERE / 'readonly_guard.js'}{sep}.",
        "--distpath", str(HERE / "dist"),
        "--workpath", str(HERE / "build"),
        "--specpath", str(HERE / "build"),
    ]


def main():
    if not (HERE / "icon.ico").is_file():
        import make_icon
        make_icon.main([str(HERE / "icon.ico")])
    import PyInstaller.__main__
    PyInstaller.__main__.run(pyinstaller_args())
    exe = HERE / "dist" / (EXE_NAME + ".exe")
    print(f"完成：{exe}" if exe.is_file() else "打包结束，但没找到 exe，请看上面的输出")
    return 0 if exe.is_file() else 1


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    sys.exit(main())
