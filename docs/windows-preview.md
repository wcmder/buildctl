# Windows preview validation

Windows 11 x64 is the initial preview target. All native Windows checks below are **unverified**. The macOS review exercised Windows command construction, sandbox preflight decisions and workflow recovery with local fixtures. Record those simulations separately from native evidence.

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
