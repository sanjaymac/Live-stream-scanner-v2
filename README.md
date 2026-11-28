# Live Sports Search — Streamlit Cloud bundle

Self-contained copy of the live search + monitoring app (Kick, Twitch, YouTube,
TikTok). Deploy it on Streamlit Community Cloud — no local machine, no VPN.

## Deploy (Community Cloud needs GitHub)

1. Create a repo on github.com (public, or private with one allowed app).
2. Upload the **contents of this folder** (not the folder itself):
   `streamlit_app.py`, `monitor.py`, `copy_ui.py`, `live_platforms/`,
   `platforms/`, `requirements.txt`, `packages.txt`, `runtime.txt`,
   `.gitignore`.
   Never upload `tiktok_tools/node_modules` or `monitor_store.json`.
3. Go to share.streamlit.io → **New app** → pick repo/branch → main file
   `streamlit_app.py` → Deploy.
4. The build installs `requirements.txt` (pip) and `packages.txt`
   (nodejs, npm, chromium via apt). Takes a few minutes the first time.

### Files-only upload (GitHub refuses folders)

Some browsers cannot drag folders into GitHub's upload page. In that case
upload only `streamlit_app.py`, `bundle.zip`, `requirements.txt`,
`packages.txt`, `runtime.txt` (that set is in `github_upload_files.zip`).
On first run the app unpacks `bundle.zip` (adapters + modules) next to itself,
so no folders are needed in the repo.

## TikTok

- The first TikTok search on a fresh container runs `npm install tiktok-signature`
  (~20–40 s) and launches headless Chromium from the system `chromium`
  package; later searches are fast.
- The cloud host is outside India, so no VPN/proxy is needed for reachability,
  **but** TikTok may treat AWS datacenter IPs as bots and return empty results.
  Test one search right after deploying.
- If TikTok returns nothing or a challenge: set a secret `HTTPS_PROXY`
  (an HTTP/SOCKS exit outside India) in the app's Settings → Secrets; the app
  and the signer subprocess both use it. Alternatively run the whole app on a
  VPS instead of Community Cloud.
- Optional: `TIKTOK_SIGNER_URL` secret points the app at a remote signer
  instance (e.g. on a small VPS) instead of starting one locally.

## Things that differ from local

- **Disk is ephemeral.** `monitor_store.json` (triage state) is lost whenever
  the app reboots or sleeps after ~12 h idle; the signer re-installs on next use.
  Move monitoring state to external storage if you need it kept.
- Free apps have a memory cap (~1–2.7 GB); headless Chromium plus Streamlit
  fits, but leave it alone while it signs.
- Keep this folder in sync with the local project: adapters live in
  `live_platforms/`, UI in `streamlit_app.py` (copy of `live_app.py`).