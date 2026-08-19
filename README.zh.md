# PiWeb Launcher

[English](README.md) | 中文

适用于 Windows x64 的 `@agegr/pi-web` 与
`@earendil-works/pi-coding-agent` 启动器。

这是一个独立的社区启动器，与上述软件包的维护者不存在隶属关系，也未获得其官方背书。

启动器具备以下功能：

- 自动检测并复用兼容的 Node.js 和 Git；
- 缺少 Node.js 时，仅为当前 Windows 用户安装；
- 优先从官方来源下载缺失的运行环境，下载失败或速度过慢时自动切换至可信镜像；
- 为两个受管理的 npm 软件包提供可持久保存的自动更新开关；
- 使用六小时版本缓存，并将前台更新检查限制在 800 毫秒内，较慢的检查结果会保存供下次启动使用；
- 自动保存所选主机、端口和自定义地址设置；
- 只安装或更新确有需要的 npm 软件包，仅在 Node.js 或 Git 缺失、损坏或不兼容时才进行更改；
- 直接使用 `node.exe` 启动 PiWeb，不经过命令行外壳；
- 软件源不可用或更新失败时，回退到经过验证的本地软件包。

运行状态和日志保存在 `%LOCALAPPDATA%\PiWebLauncher`。由启动器管理的
Node.js 安装在 `%LOCALAPPDATA%\Programs\NodeJS`，并会加入当前用户的
`PATH`。已经打开的终端需要重新启动才能识别新的环境变量。

## 下载

前往 [GitHub Releases](https://github.com/FenGGe-ing/pi-web-launcher/releases/latest)
下载最新版 Windows 可执行文件。

可执行文件目前没有数字签名，因此 Windows 首次运行时可能显示 SmartScreen 警告。

## 开发

```powershell
.\run_tests.ps1
```

可选的后端直接集成冒烟测试：

```powershell
$env:PYTHONPATH = 'src'
py -3.12 tools\smoke_backend.py
```

## 构建

```powershell
.\build.ps1 -Clean
```

重新构建的可执行文件位于 `dist\PiWeb.exe`。构建过程不会自动覆盖旧版可执行文件。

## 许可证

PiWeb Launcher 使用 [MIT 许可证](LICENSE)。启动器安装或管理的第三方软件包
仍受各自许可证约束。
