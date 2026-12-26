"""仅复制明确列出的构建产物和合成样例，输出到一个全新的本地目录。"""
import hashlib
import json
from pathlib import Path
import shutil
import sys
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
tauri = root / "src-tauri"
release = tauri / "target" / "release"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package(dest, *, portable_only=False):
    version = json.loads((tauri / "tauri.conf.json").read_text("utf8"))["version"]
    setup = f"排课助手_{version}_x64-setup.exe"
    app = release / "paike-assistant.exe"
    engine = release / "resources/engine/engine.exe"
    template = release / "resources/input_template.xlsx"
    if not (digest(engine) == digest(root / "engine/dist/engine.exe")
            == digest(tauri / "resources/engine/engine.exe")):
        raise SystemExit("引擎副本不一致，请重新构建")
    if digest(template) != digest(tauri / "resources/input_template.xlsx"):
        raise SystemExit("模板副本不一致，请重新构建")
    if any(f.stat().st_mtime > app.stat().st_mtime for f in
           [*list((root / "ui").glob("*.html")), root / "ui/style.css", tauri / "src/main.rs"]):
        raise SystemExit("外壳或界面有更新，请重新构建")
    sources = {
        "排课助手.exe": app,
        "resources/engine/engine.exe": engine,
        "resources/input_template.xlsx": template,
        "示例/走班示例-4班.xlsx": root / "engine/test_input_walk/input.xlsx",
        "示例/留班与并入-4班.xlsx": root / "engine/test_input_walk/留班与并入.xlsx",
        "使用说明.txt": root / "docs/本机使用说明.md",
    }
    installer = release / "bundle" / "nsis" / setup
    # Tauri 写完 NSIS 后还原主程序的 bundle 标志，修改时间可能晚几毫秒。
    if not portable_only and (not installer.is_file() or installer.stat().st_mtime + 2 < app.stat().st_mtime):
        raise SystemExit("请先生成相同版本的安装包")
    if dest.exists():
        raise SystemExit("交付目录已存在，请指定新路径，避免覆盖或混入其他文件")
    dest.mkdir()
    portable = dest / "便携版"
    archive = dest / f"排课助手_{version}_x64-便携版.zip"
    with ZipFile(archive, "x", compression=ZIP_DEFLATED, compresslevel=2) as z:
        for name, src in sources.items():
            target = portable / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            if digest(src) != digest(target):
                raise SystemExit(f"复制失败 {name}")
            z.write(target, name)
    with ZipFile(archive) as z:
        if set(z.namelist()) != set(sources) or z.testzip() is not None:
            raise SystemExit("便携版压缩包校验失败")
    outputs = [archive, *(portable / name for name in sources)]
    if not portable_only:
        shutil.copyfile(installer, dest / setup)
        if digest(installer) != digest(dest / setup):
            raise SystemExit("安装包校验失败")
        outputs.insert(0, dest / setup)
    (dest / "SHA256.txt").write_text("".join(
        f"{digest(p)}  {p.relative_to(dest).as_posix()}\n" for p in outputs), "utf8")
    label = "便携版" if portable_only else "安装包及便携版"
    print(f"v{version} {label}校验完成")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path, help="新交付目录")
    parser.add_argument("--portable-only", action="store_true", help="只生成和校验便携版")
    args = parser.parse_args()
    package(args.dest.resolve(), portable_only=args.portable_only)
