## Built-in Clients

A list of the download clients Kapowarr has built-in. It uses these to download from multiple download services used by GetComics. Clicking on one of them shows a window with more information and, if the client has support for it, an option to enter credentials (see below).

### Credentials

If you have an account with Mega or Pixeldrain, Kapowarr has the ability to use this account. If you provide your login credentials for the service, Kapowarr will then take advantage of the extra features that your account has access to (higher speeds and limits, usually). You can enter the credentials by clicking on the client and filling in the form.

## Torrent Clients

By adding at least one torrent client, Kapowarr is able to download torrents.

!!! warning "Using localhost in combination with a Docker container"
    If the torrent client is hosted on the host OS, and Kapowarr is running inside a Docker container, then it is not possible to use `localhost` in the base URL of the torrent client. Instead, the IP address used by the host OS must be used.

## SABnzbd (connection setup)

In **Settings → Download Clients → External Download Clients**, add **SABnzbd**. Use the SABnzbd base URL as seen from Kapowarr, including any URL base (for example, `http://sabnzbd:8080/sabnzbd`), but leave off `/api`. Enter the full **API Key** from SABnzbd's General settings, not the NZB key, and click **Test**.

Set **Category** to an existing SABnzbd category. The add form suggests `comics`; leave it blank to use SABnzbd's default routing. Existing clients keep their previous routing until edited. Kapowarr checks that the category exists and sends it on new grabs. It tracks only its own jobs by SABnzbd job ID and uses the completed path reported by SABnzbd, so the remote mapping must cover the category's actual output folder.

Grab a matching release from [Prowlarr manual search](./indexers.md#prowlarr-newznab) to send it to SABnzbd and track it in **Activity → Queue**. Kapowarr resumes tracking after a restart without submitting the job again.

Kapowarr attempts an import when a tracked SABnzbd job completes. If both containers see the completed files at the same absolute path, no **Remote Path Mapping** is needed. For example, mount the shared Usenet directory at `/data/downloads/usenet` in both containers. Without a mapping, Kapowarr only accepts readable job paths inside SABnzbd's configured completed folder for the selected category, without following symlinks. Keep the completed directory separate from the library root and outside Kapowarr's temporary download folder. The SABnzbd source can be mounted read-only; the library destination must be writable.

If the paths differ, add a **Remote Path Mapping**. For example, if SABnzbd reports `/data/downloads/usenet/complete/comics/<job>`, use `/data/downloads/usenet/complete/comics` as the **Remote Path** and, if that same category directory is mounted at `/downloads/comics` in Kapowarr, use `/downloads/comics` as the **Local Path**. Map the category directory, not the individual job. A matching explicit mapping takes precedence over the same-path check.

Import currently supports one clearly matched CBZ or ZIP for a regular issue, either as the reported file or directly inside the job folder. If Kapowarr cannot import safely, the job stays in **Needs Import** with the reason from the last attempt, even after a restart. For mount or mapping problems, use the queue entry's **Remote Path Mappings** link to open that section of Settings if a mapping is needed. After correcting the problem, click **Retry Import** on the same queue entry; do not grab again. Restarting does not automatically retry a job already in **Needs Import**.

If SABnzbd leaves numbered RAR parts (such as `release.part01.rar`) next to the unpacked comic, Kapowarr leaves them in place and does not count them as additional comics. A standalone RAR or another comic archive still blocks the import.

Kapowarr copies the archive, links it to the issue, and records it in Activity History. It does not replace existing files, delete the SABnzbd job or source archive, or search for a replacement. Removing an entry from the queue only stops tracking it.

If Kapowarr stops after placing the archive in the library but before recording the import, the next attempt can report that the destination file already exists. Kapowarr preserves that file and does not assume it belongs to the queued job. Review the existing file and its issue association before resolving the conflict, then retry the same queue entry instead of grabbing again.

If SABnzbd reports a terminal failure, the job stays in Activity Queue as **Failed**, and Kapowarr records the failure once in Activity History. Check SABnzbd History for full details. A temporary client outage does not count as a failed download. Stopping tracking does not remove the SABnzbd job or its files, and Kapowarr does not grab a replacement automatically.

In **Activity → History**, choose **Failed** to see failures across all pages. **Unknown** shows older entries with no recorded outcome. **Clear History** is available only in **All outcomes** and clears Kapowarr's entire download history after confirmation, not the download client's history.

For a **Failed** entry, **Remove & Block Release** stops tracking and blocks that exact release from that indexer. Other releases for the issue remain eligible. Remove the entry in **Activity → Blocklist** to allow another manual grab. The block uses the indexer's release identity, not the NZB URL; if an indexer supplies no stable GUID and changes the fallback identity, it can appear as a different release. Nothing is deleted from SABnzbd, and warnings or import problems do not create blocks.

The SABnzbd message “Unpacking failed, write error or disk is full?” appears as a **Warning**, not a terminal failure. Check free space and write permissions in SABnzbd. Kapowarr keeps tracking the same job and can import it if SABnzbd later reports that job completed. It does not retry the job itself.

**Not Found in SABnzbd** means Kapowarr checked both the queue and history but found no live entry for the tracked job. **Status unavailable** means the check itself did not succeed. Neither state records a failure or triggers a replacement. Kapowarr keeps checking the same job until it reappears or you stop tracking it.

If a job was reported complete but SABnzbd cannot confirm it just before automatic import, Kapowarr keeps checking rather than asking for a manual import. A confirmed completed job with an actual import blocker, such as a missing path mapping, still appears as **Needs Import**.

## Remote Path Mappings

When a remote download client and Kapowarr do not run on the same machine (because at least one of them is on another machine or in a Docker container), then filepaths could not match up. For example, a torrent client might be running in a Docker container where the download folder is at `/downloads` which maps to `/home/media/downloads` on the host while Kapowarr is running on the host. Then when Kapowarr reaches out to the torrent client, it'll report that the file is located at `/downloads/file.ext`. But Kapowarr can actually find it at `/home/media/downloads/file.ext`. 'Remote Path Mappings' allows you to add such a mapping so that Kapowarr can translate filepaths that are reported by the external download client to where it can actually find it.

When adding a remote mapping, choose the client it's for and then set the paths. The remote path is the path that the client reports (e.g. `/downloads`). The local path is the path that Kapowarr should actually look (e.g. `/home/media/downloads`).

For SABnzbd, use **System → Status → SABnzbd Import Paths → Check folders** to check the configured completed folder. This is read-only and does not submit a download or test whether any particular job can be imported.

!!! warning "Cross-OS remote mapping"
    Kapowarr currently does not support remote mappings between different operating systems. So for example, if a client is running on Windows and Kapowarr on Linux, then it currently doesn't support translating those. 
