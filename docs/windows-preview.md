# Windows preview validation

Windows 11 x64 is the initial preview target. All native Windows checks below are **unverified**. The macOS review exercised Windows command construction, sandbox preflight decisions and workflow recovery with local fixtures. Record those simulations separately from native evidence.

## Running the native checks

From the root of a disposable local NTFS checkout, use a standard PowerShell session with an editable installation in the project virtual environment. Keep TEMP and TMP on local NTFS too. Run this block once per Python version. Stop at the first failure and retain the output with the Windows build and package versions.

```powershell
$python = ".\.venv\Scripts\python.exe"
Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, BuildNumber, OSArchitecture
& $python -m pip list --format=freeze
if ($LASTEXITCODE) { throw "Package inventory failed" }
& $python -W error -m unittest discover -s tests
if ($LASTEXITCODE) { throw "Regression suite failed" }
& $python -m compileall -q buildctl tests
if ($LASTEXITCODE) { throw "Compilation failed" }
git diff --check
if ($LASTEXITCODE) { throw "Whitespace check failed" }
& $python -B -W error tests\windows_native.py
if ($LASTEXITCODE) { throw "Native sandbox check failed" }
```

The opt-in script prints Python, Git and Codex versions. It exercises the production Windows preflight for all 13 agent configurations in `tests/agent_profiles.py` using a scripted loopback endpoint. It stops before authenticated dispatch. It then checks workspace writes through Verify and reads both collector logs and their completion records. The network-enabled profile uses a local listener and synthetic data. No private gateway or lab is required.

Review the suite's skips and confirm that the native launcher, file identity and Job Object tests actually ran. A passing sandbox check alone leaves the rest of the checklist open. Record each platform's results in a new [dated matrix](../structure.md#compliance-records).

## Windows CI checklist

Use a standard-user Windows 11 x64 runner, a local NTFS workspace and local fixtures. Record the Windows build and exact Python, Git, Codex and dependency versions. Exercise Python 3.11 and at least one newer supported version.

| Area | Required native evidence |
| --- | --- |
| Installation and CLI | Install from local packages. Exercise PowerShell startup, interactive prompts, explicit overrides and absolute executable discovery. Verify the `distlib` Git launcher preserves Unicode, spaces, quoting and metacharacters while enforcing inspection-only policy. Establish the minimum compatible Codex version. |
| Agent sandbox | Run native `codex exec` against the credential-free loopback Responses fixture. Establish stage-specific write access, protected path restrictions, offline network denial and rejection before dispatch when preflight fails. |
| Verify and Collect | Exercise direct-command preflights independently. Establish that the workloads reuse the checked profile and that each preflight rejects inadequate filesystem or network controls before workload dispatch. |
| Process ownership | Verify suspended launch, kill-on-close Job Object assignment before resume and descendant cleanup after success, failure, timeout and interruption, including inside the CI runner's own Job Object. |
| Locking | Verify cross-process contention and release for both run and in-place locks, including release after interruption. |
| Filesystem and publication | Check native file identity, rejection of reparse points, Windows case handling, ignored-file fingerprints, Unicode and pinned paths, and nested artifact restoration while preserving user edits. |
| Workflow recovery | Run the full native suite and exercise format-11 interruption and same-platform resume before and after checkpoints. Use simulated operations to verify retained evidence, independent readback before retrying an uncertain operation and absence of duplicate execution. |

Current macOS and simulated evidence is available in the [compliance records](compliance/).
