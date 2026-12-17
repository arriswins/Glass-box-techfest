# GlassBox final submission checklist

**The fastest route for the hackathon is a temporary HTTPS judge link from your own laptop in India.** A tunnel forwards browser traffic to your FastAPI server; Delta sees the laptop's outbound IP. Quick tunnels are temporary development links, not permanent production hosting. Confirm they meet the organizer's link rules. Use a stable India-region VPS if a durable hosted link is required.

## A — today: create a functioning judge URL

1. Extract the ZIP; stop older GlassBox processes. Back up old paper journals first. The hosted launcher uses a separate `%LOCALAPPDATA%/GlassBoxHosted/judge.sqlite3`, not your personal Windows database.
2. For an optional local check, run `start_windows.bat` and close the local server before starting the judge launcher. Connect a **Delta Demo** key with read and trading permission; whitelist the laptop's actual authorized IPv4/IPv6. Never paste credentials into GitHub or chat.
3. Download Windows cloudflared from the official [Cloudflare download page](https://developers.cloudflare.com/tunnel/downloads/). Rename the installed/downloaded binary to `cloudflared.exe` and put it alongside the launcher, or install it on PATH.
4. Double-click `launch_judge_host.bat`. Choose a unique strong judge-access password (at least 16 characters). It starts a separate testnet-only instance at port 8014 and an HTTPS tunnel. It forcibly locks production keys and real funds.
5. Copy the printed `https://…trycloudflare.com` URL. Open it on a second device, ideally on mobile data. Browser login username: `glassbox`; password: what you chose. Give access password privately to judges, not in the public README/repo.
6. Connect **your Demo account key/secret in Delta Exchange Connection** on the browser you will use. Credentials are not shared across browsers. Verify market feed, account balance, strategy, paper trade and guarded Demo order. To prove actual submission, after a risk preview personally confirm a small testnet order and inspect the returned order ID and state in Delta Demo. Exit any position via reduce-only close; confirm bracket orders in Delta. No real-money trade is needed.
7. Keep laptop awake, internet active and both terminal windows running. Do not restart the tunnel during judge review: the URL changes. Disconnect the key and stop the tunnel when judging ends.

Quick tunnel instructions and limitations: https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/

## B — create the GitHub repository

1. Go to https://github.com/new. Sign in to your own account. Create an empty repository named `glassbox-techfest`. Choose Public if permitted by the event and data permissions, otherwise Private and grant judges access. Do not initialize a README if pushing the local source.
2. Install Git for Windows if needed (https://git-scm.com/download/win). Open CMD in the extracted **GlassBox** folder (the folder containing server.py). Run:
   ```bat
   git init
   git add .
   git status --short
   git diff --cached --stat
   git commit -m "GlassBox Techfest final prototype"
   git branch -M main
   git remote add origin https://github.com/YOUR_USERNAME/glassbox-techfest.git
   git push -u origin main
   ```
   If Git asks for your name/email, configure your own Git author information and rerun the commit. Sign in through Git Credential Manager/browser when asked. Never paste a personal access token into chat, source files or a command URL. Check staged files before pushing: no .env, keys, database, personal journals or cloudflared binary. `.env.example` is safe placeholder config.
3. Send judges the actual GitHub URL. The included `README.md` and `README_2_PAGE.pdf` are your technical submission, not your original pitch deck. Supply the actual verified URLs separately. Keep the judge password private.
4. Open the repository as a logged-out reader (public) or a judge account (private with access) and verify the files are visible. The source and fitted ML artifact are included, but historical model data publication is subject to Delta's permission (organizer allowed display; do not assume redistribution rights). If unsure, make repository private and grant judges access.

Reference: https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github

## C — durable server deployment (India static outbound IP)

A typical non-Indian cloud region may fail authenticated Delta India API requests. Official Delta docs require IP whitelist eligibility for normal India accounts. A production server must be based in an eligible India region with a verified static outbound address. Example: an AWS Lightsail instance in Mumbai, with a static IP and HTTPS domain/tunnel; this requires your cloud account and may cost money. Verify actual egress IP and API key compatibility before relying on it. Do not route around geographic or account restrictions.

- Clone your GitHub repo onto the India server. Install Python 3.12, use a virtual environment, and install `requirements.txt`.
- Configure server environment: `GLASSBOX_HOSTED=1`, `GLASSBOX_JUDGE_MODE=1`, `GLASSBOX_ALLOW_LIVE_TRADING=0`, a unique 16+ character `GLASSBOX_ACCESS_PASSWORD`, optional NVIDIA key, and `GLASSBOX_DB` on persistent storage.
- Run one worker: `uvicorn server:app --host 127.0.0.1 --port 8013 --workers 1`. Use a process supervisor; terminate HTTPS at a configured reverse proxy or named Cloudflare tunnel. Do not expose the raw HTTP port publicly. No exchange credentials in server environment: the authenticated user's credentials are entered in the secure UI.
- Docker option: `docker build -t glassbox .`; run the container behind TLS, mount a writable persistent volume at /data, provide environment secrets via a private env file, and map only loopback. Default image disables production funds. Ensure the volume is writable by UID 10001.
- Render alternative: repo contains optional `render.yaml`; link GitHub in Render, Python build `pip install -r requirements.txt`, start `uvicorn server:app --host 0.0.0.0 --port $PORT --workers 1`. Configure the password and optional NVIDIA key in Render Environment. **Render is not a guaranteed Delta-authenticated host**; first verify actual egress/IP requirements. Free services can restart/sleep and local disk may be ephemeral; it is not a good execution host for real funds.

Refs: https://docs.delta.exchange/#authentication ; https://render.com/docs/deploy-fastapi ; https://render.com/docs/outbound-ip-addresses ; https://docs.aws.amazon.com/lightsail/latest/userguide/lightsail-create-static-ip.html

## D — automated testnet session

Close the local instance after testing. Start the judge launcher and open the HTTPS link. The launcher uses HTTP/2 transport for networks that block QUIC. The judge workspace has its own database, so check your saved strategies there. Each browser supplies its own Demo credentials. Run one bot per server and keep the tab accessible to the person who authorized it.

In Automated Delta Demo choose a USD-risk futures strategy, set the margin allocation and lots, review the plan and type `START DELTA DEMO`. For a short walkthrough, use a 1m interval. Show the raw decision, requested and approved lots and any returned order ID. Compare the order and fills on Delta Demo. If the market gives no signal, show the reason and use the separate manual risk preview for a size comparison.

Use Stop & close, verify the position and remaining orders directly on Delta Demo, then disconnect before closing the tunnel. A stop request can fail. A server restart cannot resume or close the previous session automatically.

## E — submission

- Send the verified HTTPS link and share the site password privately with judges.
- Give judges access to the correct GitHub repository. Exclude credentials and personal records.
- Include the V7 two-page PDF and README.md. Keep both aligned with the build.
- Show measured inputs and observed outcomes. Distinguish actual testnet fills from estimates of commercial impact.
