# Steamless 3.1.0.5（随插件分发，未修改）

- 项目：Steamless — SteamStub DRM Remover
- 作者：atom0s（https://github.com/atom0s/Steamless）
- 版本：v3.1.0.5（发布资产 `Steamless.v3.1.0.5.-.by.atom0s.zip`）
- 许可：Creative Commons Attribution-NonCommercial-NoDerivatives 4.0
  International（CC BY-NC-ND 4.0）—— 见同目录 `LICENSE`。
  本项目**原样**分发，未修改其中的任何文件；仅用于本机已安装游戏
  exe 的 SteamStub 壳移除（非商业用途）。
- 目录说明（与原版发布包一致，仅去掉 GUI `Steamless.exe` 与示例 zip）：
  - `Steamless.CLI.exe` / `.config`：命令行主程序（.NET Framework 4.5.2）
  - `Plugins/*.dll`：Steamless 插件（Steamless.API + 各 Variant 解包器 + SharpDisasm）
- 在 DroidDeck（aarch64 Linux 容器）里通过 Mono 运行：
  `mono Steamless.CLI.exe -f <exe> --exp --realign`
  - Steamless 的插件只从 `Plugins/` 子目录加载（缺了会报 "No plugins were loaded"）；
  - 但 Mono 只在 exe 同级解析程序集（`Steamless.API.dll`），
    所以运行前需要把 `Plugins/*.dll` 复制一份到 `Steamless.CLI.exe` 同级
    （sff_dd/steamstub.py 的 `_ensure_flat_dlls` 会自动做）。
