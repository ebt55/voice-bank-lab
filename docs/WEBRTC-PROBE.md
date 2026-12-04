# Native Windows WebRTC probe

The browser and Python process run natively on Windows x64. The probe uses Pipecat 1.16.0 SmallWebRTC, aiortc 1.16.0 and the installed Microsoft Edge browser. The Python graph is SmallWebRTC input → synthetic tone processor → SmallWebRTC output. The probe exercises that graph with synthetic audio on both sides of the connection.

## Install and run

On Windows x64, install CPython 3.13, uv and Edge. The tested versions were Windows 11 build 26200, CPython 3.13.12, uv 0.13.1 and Edge 148.0.3967.70. Open PowerShell at the repository root and run:

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD '.cache\uv-probe'
uv venv .venv-probe --python 3.13 --no-python-downloads
uv pip sync --python .\.venv-probe\Scripts\python.exe tools\probe\requirements-windows.txt

$env:LOGURU_LEVEL = 'WARNING'
.\.venv-probe\Scripts\python.exe tools\probe\run.py --output .work\webrtc-probe\edge.json
```

The [Windows package pins](../tools/probe/requirements-windows.txt) include aioice 0.13.0, PyAV 19.0.2, pylibsrtp 1.0.0 and Playwright 1.56.0. The native packages installed from wheels. The resolver also built a wheel for the pure-Python `docopt` dependency. Playwright starts the installed browser channel directly with a disposable profile. The initial sync downloads Python packages from PyPI. The probe itself uses loopback and authenticates to no services. [Pipecat's SmallWebRTC documentation](https://docs.pipecat.ai/api-reference/server/services/transport/small-webrtc) · [aiortc release metadata](https://pypi.org/project/aiortc/1.16.0/) · [PyAV Windows x64 abi3 wheel](https://pypi.org/project/av/19.0.2/#av-19.0.2-cp312-abi3-win_amd64.whl) · [pylibsrtp release files](https://pypi.org/project/pylibsrtp/1.0.0/#files) · [Microsoft's Edge Playwright guide](https://learn.microsoft.com/en-us/microsoft-edge/playwright/)

The harness binds the HTTP listener and Python ICE UDP sockets to `127.0.0.1`. It checks both signaled SDPs for loopback host candidates, then checks the selected pair reported by Edge. Both peers supply empty ICE server lists. The Python process limits aioice's address enumeration for the duration of the probe. Chromium's loopback switch adds the interface, and the disposable profile grants a fake camera permission for ICE enumeration. Microphone use is disabled for the page, and it opens no capture devices. The remote track is attached to a media element to start Chromium playout. Headless browser output is muted while Web Audio analyzes the decoded track. [Chromium loopback implementation](https://github.com/chromium/chromium/blob/main/third_party/blink/renderer/platform/p2p/ipc_network_manager.cc) · [Chromium media permission check](https://github.com/chromium/chromium/blob/main/third_party/blink/renderer/platform/p2p/filtering_network_manager.cc) · [Chromium remote media issue](https://issues.chromium.org/issues/40094084)

## Acceptance

The harness exits successfully after three consecutive measurement intervals of at least ten seconds each. Every interval must have connected WebRTC and DTLS, the selected loopback UDP host pair, and rising Opus RTP packets and bytes in both directions. Pipecat measures the browser's decoded 440 Hz tone at 48 kHz mono. The browser measures the separate 880 Hz tone returned by Pipecat. The probe tests decoded signal at both endpoints. Speech services, physical playback, real microphone capture and agent-turn latency are outside this test.

On 19 November 2026 IST, the command exited 0 after 30.38 seconds of measurement. After the baseline, Edge sent 1,519 Opus packets and received 1,520. Its inbound packet loss counter stayed at zero. Pipecat decoded 1,519 of 1,519 frames above the RMS threshold with interval peaks from 440.02 to 440.04 Hz. Edge detected the returned tone at 878.91 Hz in 150 of 150 PCM observations. The browser FFT bin width was 11.72 Hz. See the [raw Edge counters and PCM measurements](../tools/probe/windows-edge-evidence.json).

During setup, Chromium gathered no loopback candidate before the temporary fake-camera permission was added. An early Edge attempt established the peer and exchanged Opus packets while decoded downlink samples stayed silent until the track was attached to a media element. Pipecat's missing video transceiver and data channel timeout warnings are expected for this media-only probe. It can also log a media stream warning during peer shutdown.
