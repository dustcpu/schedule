fn main() {
    // ⚠️ 打包门禁：确认排课引擎真的在。
    //
    // 为什么必须断言：`src-tauri/resources/engine/` 被 .gitignore 忽略，engine.exe
    // 全靠**手工**放进去。于是全新 clone 上跑 `cargo tauri build` 会**静默产出一个
    // 不含引擎的安装包** —— v0.1.0~v0.1.10「安装版全部不可用」就是这个成因。
    // 当时只修了症状（改引擎查找路径），没装门禁，同类事故会原样重演（2026-10-16 审计）。
    //
    // 让它在**构建期**就炸掉，比发布之后被教务发现便宜得多。
    let root = std::path::PathBuf::from(
        std::env::var("CARGO_MANIFEST_DIR").unwrap_or_else(|_| ".".to_string()),
    );
    let engine = root.join("resources").join("engine").join("engine.exe");
    if !engine.exists() {
        panic!(
            "\n\n打包中止：找不到排课引擎 {}\n\
             这个文件被 .gitignore 忽略，必须手工放进去：\n\
             \x20 1) cd engine && \"D:\\python\\python.exe\" build_exe.py\n\
             \x20 2) 把 engine/dist/engine.exe 复制到 src-tauri/resources/engine/engine.exe\n\
             找不到它就会打出「装了也排不了课」的安装包，所以这里直接拦下。\n\n",
            engine.display()
        );
    }
    tauri_build::build()
}
