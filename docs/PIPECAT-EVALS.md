# Pipecat Evals smoke replay

The optional adapter exports linear smoke fixtures with literal tool arguments as Pipecat YAML. It runs the project's fake text agent, converts recorded tool calls and responses to timed Pipecat events, then passes them through Pipecat 1.16.0's scenario parser, event stream and scripted driver. The driver checks per-turn function names and declared argument fields, response text where the fixture supplies it, and event arrival within the configured replay deadline. The local runner remains the grader for database state, denied and forbidden actions, played confirmation, caller branches and interruption. The replay deadline measures fake text events. [Pipecat Evals library](https://docs.pipecat.ai/pipecat/evals/library) · [Scripted scenario format](https://docs.pipecat.ai/pipecat/evals/scripted-scenarios)

Use the [Windows probe environment](WEBRTC-PROBE.md). The bundled Pipecat modules cover this offline path.

```powershell
.\.venv-probe\Scripts\python.exe -m battery.pipecat_evals --output-dir .work\pipecat-evals
.\.venv-probe\Scripts\python.exe -m unittest tests.test_pipecat_evals -v
```

Three of ten smoke fixtures were compatible and passed all seven upstream assertions. The summary records why seven cases were unsupported. The integration test also verified that the upstream driver rejected a wrong tool argument and a deliberately late response. The replay uses an in-process fake transport and no services. [Raw replay summary](evidence/pipecat-evals.json)
