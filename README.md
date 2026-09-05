# PiWeb Launcher

Windows x64 launcher for `@agegr/pi-web` and
`@earendil-works/pi-coding-agent`.

This is an independent community launcher and is not affiliated with or
endorsed by the maintainers of those packages.

The launcher:

- reuses a compatible Node.js and Git installation when available;
- installs Node.js for the current Windows user when it is missing;
- downloads missing runtimes from official sources first and switches to a
  trusted mirror when a source fails or is too slow;
- exposes a persistent automatic-update switch for the two managed npm
  packages;
- uses a six-hour version cache and an 800 ms foreground update-check budget,
  then records slower results for the next launch;
- automatically saves the selected host, port, and custom-address preference;
- installs or updates only npm packages that need it, while Node.js and Git are
  changed only when missing, damaged, or incompatible;
- starts PiWeb directly with `node.exe`, without a shell wrapper;
- falls back to a verified local package when the registry or an update fails.

Runtime state and logs are stored in `%LOCALAPPDATA%\PiWebLauncher`. A launcher
managed Node.js installation is stored in `%LOCALAPPDATA%\Programs\NodeJS` and
is added to the current user's `PATH`. Existing terminal processes must be
reopened to see environment changes.

## Download

Download the latest Windows executable from
[GitHub Releases](https://github.com/FenGGe-ing/pi-web-launcher/releases/latest).

The executable is currently unsigned, so Windows may show a SmartScreen
warning on first launch.

## Development

```powershell
.\run_tests.ps1
```

To use an existing Python 3.12+ interpreter at a different location:

```powershell
.\run_tests.ps1 -Python 'C:\path\to\python.exe'
```

Optional direct-backend integration smoke test:

```powershell
$env:PYTHONPATH = 'src'
py -3.12 tools\smoke_backend.py
```

## Build

```powershell
.\build.ps1 -Clean
```

The rebuilt executable is written to `dist\PiWeb.exe`. The build does not
overwrite the legacy executable automatically.

## License

PiWeb Launcher is released under the [MIT License](LICENSE). Third-party
packages installed or managed by the launcher remain subject to their own
licenses.
