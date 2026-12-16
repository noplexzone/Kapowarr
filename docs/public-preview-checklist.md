# Public preview release checklist

This branch is a candidate, not a release. Do not deploy it over an existing installation for acceptance testing.

1. Review the reconstructed baseline separately from preview changes. Stage only intended source, tests, and docs. Exclude credentials, app data, logs, and local verification configuration. Give the candidate a commit SHA before testing an image intended for publication.
2. Run the Tests workflow against that SHA. The image must build from the checkout without a private `kapowarr:rc-*` base and return the expected JSON from `/api/public` after a fresh boot. Record the commit, local image ID (registry digest only if one exists), and workflow URL. A successful source build is not proof of byte-for-byte reproducibility; base images and dependencies are not all pinned by digest.
3. On disposable storage, boot the previous public version, create representative data, and save a backup. Upgrade a copy and confirm existing data and task history survive. Restore the backup through the app and verify the restarted instance serves the restored data. Test the rollback window separately: the app keeps the prior database until an authenticated request confirms the restore, or restores the prior database if confirmation times out. Keep a separate backup outside that window. Do not downgrade an already-migrated database in place.
4. Test a disposable SABnzbd flow: partial/completed jobs, wrong or missing path mapping, interrupted import and restart. Verify the exact issue match, no duplicate grabs or files, and no deletion of unimported data.
5. Review Tasks, Activity, Discover, History, Blocklist, Wanted, Calendar and Download Clients at desktop and phone widths. Verify direct download and artwork requests separately: shared browser requests use `X-Api-Key`, but legacy query-key access is still supported and some direct browser URLs still use it. Use HTTPS and do not retain credentials in access logs or telemetry.
6. Obtain an independent review and explicit approval before publishing. Publishing an image or branch does not authorize a production deployment.

## Candidate evidence so far

- Source-level rehearsal from `V1.3.2` (`c191dda66179`): schema 51 → 59; volume, issue, file binding, file bytes, and legacy task history preserved. Authenticated API, SQLite integrity and foreign-key checks passed. This did not run the previous public container image.
- Disposable restore rehearsal: both authenticated confirmation and timeout rollback passed across process restarts. The Docker build, container upgrade and GitHub Actions run remain separate gates.
- Chromium at 390px: System Status no longer has the SABnzbd completed-folder control; a Queue row that changes from a connection problem to a mapping blocker links to Remote Path Mappings. The Download Clients check displayed the mocked client response; the backend also has a separate read-only SAB HTTP fixture. This is not a live downloader import.
- Chromium at 390px: Blocklist found a literal match beyond the initial page, unblocked only the selected entry, and respected cancelling a full clear.
