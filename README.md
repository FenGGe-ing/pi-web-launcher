# PiWeb Launcher

Start Pi Web on Windows x64 with a single `PiWeb.exe`. Version 2.2.1 keeps
the compact 2.1.1 window and controls. The launcher draws a static frosted
glass effect inside the window. Pi Web opens unchanged in your browser.

**[Build 2.2.1 from source](#build-from-source)** ·
[Download 2.1.1 from GitHub Releases](https://github.com/FenGGe-ing/pi-web-launcher/releases/tag/v2.1.1)

![PiWeb Launcher 2.2.1 running Pi Web on port 3403 with automatic updates on](docs/screenshots/running.png)

These Windows screenshots show Pi Web 0.26.1 using temporary local ports.
The default address is `localhost:30141`.

The executable runs without a separate Python installation. Windows may show
a SmartScreen warning for unsigned builds.

## Using the launcher

Run `PiWeb.exe`. It prepares missing components, starts Pi Web and opens
`http://localhost:30141/` by default. Downloads need internet access.

The status indicator is green while running, amber while busy and red when
stopped or reporting an error. Read the text beside it for details.

- Click the **status panel** to stop or restart Pi Web. Manual restarts
  do not open a tab. Choose **打开网页** to reopen the site.
- Turn on **使用输入地址启动** to enter a host and a port from 1 to 65535.
  Valid edits save after 500 ms or on exit and apply on the next start.
  The URL at the top stays with the running service until you restart it.
- **自动更新** toggles package updates. Green means on and red means off.
  The change takes effect the next time you launch `PiWeb.exe`.
- **后台命令行** shows the backend log in a separate console.
- **退出** closes the launcher and stops a service it started. When reusing an
  existing Pi Web service, clicking the panel or exiting only disconnects.

<details>
<summary>Default address and existing services</summary>

With Pi Web stopped, turning off **使用输入地址启动** selects `localhost:30141` and
keeps the previous custom address in the disabled fields.

![Stopped launcher with the default address selected and the saved custom port visible](docs/screenshots/stopped.png)

When Pi Web is already running at the selected address, the launcher can
reuse it. Click the panel to disconnect. The other process keeps running.

![Connected to an existing Pi Web service with automatic updates off](docs/screenshots/shared.png)

</details>

## Installation and updates

The launcher reuses compatible Node.js and Git installations. When needed,
it downloads missing tools from official sources first, then trusted mirrors.
Managed Node.js goes in `%LOCALAPPDATA%\Programs\NodeJS`. Reopen terminals
after the launcher updates your user `PATH`.

Automatic updates are on by default and cover the npm packages
`@earendil-works/pi-coding-agent` and `@agegr/pi-web`. The EXE stays unchanged.
Version checks use a six-hour cache. With a complete local installation,
startup waits up to 800 ms for a check and saves slower results for the
next launch. A verified local copy can be used if an update fails.

Settings, cache and logs are in `%LOCALAPPDATA%\PiWebLauncher`. If startup
fails, check `launcher.log` and `backend.log` there. If the launcher cannot
read `settings.json`, it pauses saving. Repair the file or its permissions
and reopen the launcher.

## Build from source

On Windows x64, use PowerShell and Python 3.12 with the `py` launcher.
From the repository root, use a new output directory to preserve older builds.

```powershell
.\build.ps1 -Clean -OutputRoot .\artifacts\release-2.2.1
.\run_tests.ps1 -Python .\artifacts\release-2.2.1\.venv-build\Scripts\python.exe
```

The result is `artifacts\release-2.2.1\dist\PiWeb.exe`. The build script
installs [build dependencies](requirements-build.txt) in a virtual environment
and checks the bundled executable offline. To reuse a Python 3.12+ interpreter
with those dependencies, pass its path to `build.ps1 -Python`.

## License

This independent community launcher uses the [MIT License](LICENSE).
It has no affiliation with or endorsement from the maintainers of Pi or
Pi Web. Third-party packages retain their own licenses.
