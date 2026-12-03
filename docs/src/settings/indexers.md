This settings page allows you to manage your download indexers. Aside from the standard options, there are options that are specific to certain types of indexers. These are listed below.

## Prowlarr / Newznab

In **Settings → Indexers → Usenet**, choose **Newznab**. Enter the per-indexer feed URL shown by Prowlarr (for example, `http://prowlarr:9696/16/api`), without any query parameters. Enter the Prowlarr API key in the separate **API Key** field and click **Test**. Choose a Usenet indexer that supports the Comics category (`7030`).

If Prowlarr serves the NZB directly, no additional configuration is needed. If Prowlarr requires **Redirect** for a Usenet indexer, set `KAPOWARR_NEWZNAB_REDIRECT_HOSTS` in Kapowarr's environment to a comma-separated list of trusted upstream download hostnames (for example, `api.althub.co.za`). Use exact hostnames, not URLs or wildcards. With this setting Kapowarr follows at most one HTTPS redirect to an approved host on port 443, without forwarding Prowlarr credentials. Redirects are blocked by default. The connection test checks search only, so a passing test doesn't guarantee that a grab will work.

Results appear in **Manual Search** for a volume or issue. **Download** sends the release to SABnzbd and keeps the normal import checks. If the search result does not match, Kapowarr asks you to confirm before sending it. If you have verified a release yourself, **Force Download** lets you confirm the destination issue (choose one when searching a volume) and import one valid comic archive even if its filename does not match. Neither action replaces an existing library file or removes the SABnzbd source. **Add to blocklist** blocks that release, not the entire indexer. Results without a usable NZB URL are search-only, but can still be blocklisted. Enable a SABnzbd client before downloading. Run Manual Search again if the selection expires. Automatic Usenet grabs are not enabled.

## GetComics

### Avoid Large Downloads

GetComics offers downloads directly from their servers, but throttles the download speed significantly after downloading the first 400MB of a file. If the file is smaller than 400MB, then the download speed is never throttled. When this option is enabled, then if a file is larger than 400MB, try all external services (like Mega, MediaFire, etc.) first before resorting to downloading directly from the servers of GetComics.

### Service Preference

GetComics not only offers downloads directly from their servers, but also via services like Mega and MediaFire. When a download on GetComics is found and has multiple possible download services, this defines which service takes priority. If the first download fails, Kapowarr will try the next service in order.

If you have an account for one of these services (see [Credentials](./downloadclients.md#credentials) setting), you might want to put that one at the top, to make Kapowarr take advantage of the extra features that the account offers (extra bandwidth, higher rate limit, etc.).  
