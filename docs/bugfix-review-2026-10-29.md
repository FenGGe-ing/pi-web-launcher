# Legacy bug-fix review (2026-10-29)

Reviewed the original single-file `launcher_modern_win32.py` against the
modified backup dated 2026-10-28 and its accompanying edit-log entry. The
published project uses `src/piweb_launcher` modules, so the legacy file is
not copied over the current implementation.

| Reported fix | Review result | Current project handling |
| --- | --- | --- |
| Status watcher race | The added identity check repeats an existing check and does not make the check and assignment atomic. | Backend start, stop and close already share a lifecycle lock; shutdown cancels readiness waits and prevents later starts. |
| Install process race | Snapshotting the reference does not synchronize publication of a newly started process; assigning a completed `Popen` reference does not expose a half-constructed object. | Package installation already checks cancellation after process creation and terminates the process tree. Existing cancellation tests pass. |
| Retry log handle leak | The backup adds comments only. The old `close_specific_log_file` already closes its argument independently of the current log reference. | Fixed a separate reproducible resource issue: restarting an exited backend now releases its old job and log before reuse. Reopening an already open log preserves its handle. |
| npm nonzero exit misclassified | The original return expression already requires `returncode == 0`; moving the check before JSON parsing avoids parsing failed output but does not fix the claimed false positive. | Package installation already requires a successful exit and a verified exact installed version. Existing failure and fallback tests pass. |
| Orphaned log console | Valid: the log viewer can outlive the launcher. | Track and reuse the live viewer; allow reopening after manual closure; terminate it on launcher close. A service stop leaves the viewer available for the next start. |

## Validation

- Baseline: 119 tests passed.
- After fixes: 123 tests passed, including new coverage for viewer reuse,
  viewer cleanup, viewer reopening, repeated log opens and cleanup after
  backend exit.
- Existing real temporary-service start/stop/restart and installation
  cancellation tests remain successful.
- No EXE rebuild or full PiWeb end-to-end run was performed.
