"""Probe the owner's production origin in a separate Chrome context without opening a voice offer."""
import argparse
import hashlib
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--port", type=int, default=3000, help="Port of the local Next build")
port = parser.parse_args().port
if not 1 <= port <= 65535:
    parser.error("Expected a TCP port between 1 and 65535")
origin = f"http://127.0.0.1:{port}"
url = origin + "/call?source=microphone"
expected = hashlib.sha256(Path("web/public/playout-observer.js").read_bytes()).hexdigest()
with sync_playwright() as engine:
    with engine.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True,
                                args=["--mute-audio", "--disable-gpu", "--disable-background-networking"]) as browser:
        page = browser.new_page(service_workers="block")
        offers = []
        page.on("request", lambda req: offers.append(req.url) if req.url.endswith("/api/voice/offer") else None)
        response = page.goto(url, wait_until="domcontentloaded")
        if response.status != 200 or not page.get_by_role("button", name="Start call", exact=True).is_visible():
            raise RuntimeError("The local call page did not serve the Start call button")
        asset = page.request.get(origin + "/playout-observer.js")
        mime = asset.headers.get("content-type", "")
        if asset.status != 200 or "javascript" not in mime or hashlib.sha256(asset.body()).hexdigest() != expected:
            raise RuntimeError(f"Unexpected worklet response (HTTP {asset.status}, content type {mime!r})")
        page.evaluate("""() => {
          const button = document.createElement('button');
          button.textContent='Check local sound processor';
          document.body.appendChild(button);
          button.onclick=() => { window.processorTest=(async () => {
            const ctx=new AudioContext();
            try {
              await ctx.resume();
              await ctx.audioWorklet.addModule('/playout-observer.js');
              const node=new AudioWorkletNode(ctx,'playout-observer');
              const oscillator=ctx.createOscillator(), mute=ctx.createGain();
              mute.gain.value=0;
              oscillator.connect(node).connect(mute).connect(ctx.destination);
              const count=await new Promise((resolve,reject)=>{
                let windows=0;
                const timer=setTimeout(()=>reject(Error('No active worklet output')),6000);
                node.port.onmessage=({data})=>{ if (data.rms>.004 && ++windows>=3) { clearTimeout(timer); resolve(windows); } };
                oscillator.start();
              });
              oscillator.stop(); node.disconnect(); mute.disconnect();
              return {activeWindows:count,sampleRate:ctx.sampleRate};
            } finally { await ctx.close(); }
          })(); };
        }""")
        page.get_by_role("button",name="Check local sound processor").click()
        measured = page.evaluate("window.processorTest")
        if measured["activeWindows"] < 3 or offers:
            raise RuntimeError("Expected worklet output with zero voice offers")
        print(json.dumps({"chrome":browser.version,"page_http":response.status,"worklet_http":asset.status,
                          "mime":mime,"sha256":expected,"offer_requests":len(offers),**measured}))
