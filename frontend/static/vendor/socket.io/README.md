# Socket.IO browser client

`4.7.5/socket.io.min.js` is the unmodified [Socket.IO 4.7.5 browser distribution](https://cdn.socket.io/4.7.5/socket.io.min.js), served locally to keep the application shell independent of the CDN. The adjacent `LICENSE` comes from `socket.io-client@4.7.5` (MIT).

When updating, verify the upstream release, copy its license alongside the bundle, and update both the versioned URL and the SHA-384 integrity attribute in `frontend/templates/base.html`. Run `python -m qa.shared_shell_browser` against Chromium to check delivery under a URL prefix.
