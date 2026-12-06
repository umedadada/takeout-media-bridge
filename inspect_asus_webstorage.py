#!/usr/bin/env python3
"""Open logged-in ASUS WebStorage MySync page and capture all API calls & DOM."""

import json
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

CHROME_EXECUTABLE = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE_DIR = Path.home() / ".cache" / "takeout-media-bridge" / "chrome-profile"
TARGET_URL = "https://www.asuswebstorage.com/navigate/a/#/MySync"
OUT_PATH = Path("data/asus_inspect.json")


def main():
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    captured_requests = []

    with sync_playwright() as p:
        launch_kwargs = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": False,
            "accept_downloads": True,
            "no_viewport": True,
            "args": ["--disable-blink-features=AutomationControlled"],
            "ignore_default_args": ["--enable-automation"],
        }
        if Path(CHROME_EXECUTABLE).is_file():
            launch_kwargs["executable_path"] = CHROME_EXECUTABLE

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()

        def on_response(resp):
            try:
                req = resp.request
                rtype = req.resource_type
                ct = resp.headers.get("content-type", "")
                if rtype in ("xhr", "fetch") or "json" in ct or "xml" in ct:
                    try:
                        body = resp.text()[:4000]
                    except Exception:
                        body = "<unreadable>"
                    captured_requests.append(
                        {
                            "url": resp.url,
                            "method": req.method,
                            "resource_type": rtype,
                            "status": resp.status,
                            "req_headers": dict(req.headers),
                            "post_data": (req.post_data or "")[:1000],
                            "content_type": ct,
                            "body_preview": body,
                        }
                    )
            except Exception:
                pass

        page.on("response", on_response)
        print(f"Navigating to {TARGET_URL} ...", flush=True)
        page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)

        # Wait for page and API calls to settle
        time.sleep(10)

        cookies = context.cookies()
        storage = page.evaluate(
            """() => {
                const ls = {};
                for (let i = 0; i < localStorage.length; i++) {
                    const k = localStorage.key(i);
                    ls[k] = localStorage.getItem(k);
                }
                const ss = {};
                for (let i = 0; i < sessionStorage.length; i++) {
                    const k = sessionStorage.key(i);
                    ss[k] = sessionStorage.getItem(k);
                }
                return {
                    url: location.href,
                    title: document.title,
                    localStorage: ls,
                    sessionStorage: ss,
                    bodyTextPreview: document.body ? document.body.innerText.slice(0, 4000) : ""
                };
            }"""
        )

        snapshot = {
            "final_url": page.url,
            "storage": storage,
            "cookies_count": len(cookies),
            "cookie_names": [c["name"] for c in cookies],
            "captured_requests_count": len(captured_requests),
            "captured_requests": captured_requests,
        }
        OUT_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved snapshot to {OUT_PATH} | url={page.url} | requests={len(captured_requests)}", flush=True)
        context.close()


if __name__ == "__main__":
    main()
