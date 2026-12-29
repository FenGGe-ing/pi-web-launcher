# PiWeb Launcher

Start Pi Web on Windows x64 with a single `PiWeb.exe`. The native workbench
manages the service and its dependencies. Pi Web opens unchanged in your browser.

**[Build 2.2.0 from source](#build-from-source)** ·
[Download 2.1.1 from GitHub Releases](https://github.com/FenGGe-ing/pi-web-launcher/releases/tag/v2.1.1)

![Light service page showing the current URL, component versions, recent activity and service controls](docs/screenshots/service-light.png)

The screenshots show Launcher 2.2.0 running Pi Web 0.26.1 on Windows.
They follow a change of local port from 1355 to 1356. The default is 30141.

This independent community launcher has no affiliation with or endorsement
from the maintainers of Pi Web or Pi.

## Start and stop Pi Web

Run `PiWeb.exe`. It prepares missing components, starts Pi Web and opens
`http://localhost:30141/` by default. Downloads need internet access.
The packaged launcher runs without a separate Python installation.
Windows may show a SmartScreen warning for unsigned builds.

On **服务** (Service, `Ctrl+1`), **打开网页** reopens the site and
**复制地址** copies the current URL.

- **Managed service** — Choose **停止服务** to stop it or **启动服务** to
  restart it without opening another tab. Confirming exit stops the service.
- **Existing service** — The launcher can reuse a verified Pi Web instance.
  **断开连接** and exiting both leave the external service running.

## Address and appearance

In **设置** (Settings, `Ctrl+4`), enable **自定义地址**. Enter a hostname or
IP address without a scheme, brackets or path, plus a port from 1 to 65535.
Valid edits save after a 500 ms pause or on exit.

The new address takes effect **next time you start the service**. Until then,
**服务** shows the active URL. Turning off the switch restores
`localhost:30141` and remembers your custom values.

Use the title bar or **外观** to switch between **浅色** (light, the default)
and **深色** (dark). Your choice persists across launches.

<details>
<summary>Settings in dark mode · Address and appearance</summary>

![Dark settings page with port 1356 saved for the next start while the service still uses port 1355](docs/screenshots/settings-dark.png)

</details>

## Environment and updates

**环境与更新** (Environment and updates, `Ctrl+2`) shows Node.js, Git, Pi and
Pi Web versions and the last check result. Updates cover only two npm packages,
`@earendil-works/pi-coding-agent` and `@agegr/pi-web`. The EXE stays unchanged.

**Automatic updates** (**启动时自动更新**) are on by default. Registry results
are cached for six hours. With a complete local installation, startup waits
up to 800 ms for a version check. Slower results are saved for the next launch.

Turning off automatic updates skips routine online checks. Missing or damaged
components may still need a download. If a check or update fails, the launcher
uses a verified local copy when available.

**Manual updates** require a stopped service. For a shared instance, disconnect
and stop it where it was started. Choose **检查并更新** and confirm to check
online and install available updates. The service stays stopped and your
automatic update preference stays unchanged.

<details>
<summary>Environment in light mode · Versions and update controls</summary>

![Light environment page with all four component versions and manual updates disabled while Pi Web runs](docs/screenshots/updates-light.png)

</details>

## Logs and recovery

In **运行日志** (Logs, `Ctrl+3`), select **启动器** (launcher) or **后端** (backend).

- **暂停跟随** pauses scrolling while messages arrive. **回到底部** resumes it.
- **复制日志** copies the retained text of the selected tab.
- **打开命令行** follows `backend.log` in PowerShell. Closing the viewer leaves
  the service running.

<details>
<summary>Logs in dark mode · Read and copy output</summary>

![Dark launcher log showing the service stopping, a component check and a restart on port 1356](docs/screenshots/logs-dark.png)

</details>

| Problem | Next step |
| --- | --- |
| Service state uncertain | Choose **重新核对** to check the original request without starting another process. |
| Port occupied by another app | The launcher skips opening that site. Choose a free port in **设置**. |
| Setup failed or backend exited | Check **状态详情** and **运行日志**. Fix the reported issue, then start again or reopen the launcher. |
| Settings unreadable | Saving pauses to protect the file. Check `settings.json` and its permissions, then reopen the launcher. |

## What gets installed

The EXE is portable. Moving it leaves settings and installed tools in place.
The launcher reuses compatible Node.js (22.19.0+ with npm and npx) and Git
with Git Bash. For missing or incompatible tools it tries official downloads
first, then trusted mirrors.

| Location | Contents |
| --- | --- |
| `%LOCALAPPDATA%\PiWebLauncher` | Settings, cache, logs and any managed PortableGit installation |
| `%LOCALAPPDATA%\Programs\NodeJS` | Node.js when installed by the launcher |
| User-global npm prefix, usually `%APPDATA%\npm` | Pi and Pi Web packages |

For managed Node.js, the launcher tries to add Node.js and the npm prefix
to your user `PATH`. Reopen terminals to pick up changes. The launcher runs
Pi Web directly with `node.exe`, without a shell wrapper.

## Build from source

On Windows x64, use PowerShell and Python 3.12 with the `py` launcher.
Run this in the repository root to keep earlier builds intact.

```powershell
.\build.ps1 -Clean -OutputRoot .\artifacts\release-2.2.0
```

Run `artifacts\release-2.2.0\dist\PiWeb.exe`. Omitting `-OutputRoot` writes
to `dist\PiWeb.exe` and can replace a previous build there.

The script creates or reuses a virtual environment and installs
[`requirements-build.txt`](requirements-build.txt). To skip setup, pass
`-Python` with a Python 3.12+ interpreter that already has these dependencies.
Before signing, the build script runs the new EXE in a temporary profile
to check TLS initialization and local package detection offline.

## Development

Run `.\run_tests.ps1` or specify an interpreter from an existing build.

```powershell
.\run_tests.ps1 -Python .\artifacts\release-2.2.0\.venv-build\Scripts\python.exe
```

The optional smoke test starts an installed Pi Web backend on a temporary
loopback port, checks readiness and stops it.

```powershell
$env:PYTHONPATH = 'src'
py -3.12 tools\smoke_backend.py
```

## License

PiWeb Launcher is released under the [MIT License](LICENSE). Third-party
packages installed or managed by the launcher remain subject to their own
licenses.
