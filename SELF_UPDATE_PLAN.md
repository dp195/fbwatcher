# fbwatcher self-update plan

## Goal

Let users who installed fbwatcher through its macOS, Linux, or Windows installer check for a newer GitHub release in Settings, install it in one click, and reopen the app with their existing settings and Facebook login.

## Release and install source

- Publish stable releases for `dp195/fbwatcher`. Keep each `vX.Y.Z` release tag aligned with the Python package version in `pyproject.toml`.
- Update the installers to use an archive for the specific published release by default. Keep `FBWATCHER_SOURCE` and local development installs supported.
- Record the installed source and version in installer-managed metadata outside uv’s tool environment. Use it to identify eligible installations and retain the previous release reference for recovery. Offer an installer link to existing installs that lack this metadata, so they can switch to a supported release install.

## Check for updates in Settings

- Use the existing `httpx` dependency to query GitHub’s latest stable release endpoint from the local server. Compare the release tag with the installed package version from `importlib.metadata` using Python package version ordering.
- Check in the background when Settings opens. Cache successful checks for 24 hours and provide a **Check for updates** action that bypasses the cache. Apply a short request timeout and keep Settings usable if GitHub is unavailable.
- Show the installed and available versions and a release notes link. Show **Update and restart** for eligible installations. Keep installation user-initiated in the first version.

## Install and restart

1. Use an update endpoint protected by the same origin checks as the existing Settings write endpoints. Select the target release server-side and pass its repository archive to uv as a fixed argument. Allow one update at a time and prevent new watcher jobs from starting once shutdown begins.
2. Start a platform helper outside the uv tool environment and confirm it has started before shutting down. Stop active jobs through `JobManager`, close the local server, and have the helper wait until the app and its jobs have exited before replacing files. Reuse the logged-in user’s uv installation and tool directory.
3. Have the helper run `uv tool install --reinstall` against the selected release archive. Verify the installed version, then relaunch Settings through the installed executable using the same configuration path and UI options. If a watch job was active, restore it after Settings is ready.
4. Write the update result to the user data directory so it survives a restart. If installation or version verification fails, try reinstalling the recorded previous release and report the outcome. If recovery also fails, retain the log and display terminal instructions for rerunning the installer.

## Verification

- Test equal, older, newer, and malformed release versions, along with timeouts, missing releases, and cached responses. Use mocked GitHub responses in automated tests.
- Test that ineligible installs cannot trigger reinstall, concurrent requests start only one update, and a helper launch failure leaves the running app usable.
- Exercise the full update on Windows, macOS, and Linux with two release versions. Verify that the shortcut still works, settings and Facebook login survive, and an active watcher resumes after restart. Simulate a failed install and verify recovery and error reporting.
