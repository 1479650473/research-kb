# Research KB

A local-first research knowledge base for recording experiments, reviewing claims, searching evidence, and seeing which maintenance checks need attention. The included corpus is synthetic. The UI and most CLI messages are in Chinese.

## Quick start

Requires Python 3.12 or later. From the repository root:

~~~sh
python -m pip install -r requirements.txt
python research/tools/rs.py validate --strict
python research/tools/rs.py index
python research/tools/rs.py resume --write
python research/tools/experiment_replay_inventory.py
python research/tools/kb_store.py freeze
python research/tools/rs.py search "engine" --retrieval h0
python research/tools/rs.py preflight "engine"
python research/tools/kb_dashboard.py --open
~~~

The dashboard listens on loopback at `http://127.0.0.1:8765/`. Search and the dashboard read local files. This release uses a local lexical and linked-evidence index. Use `--help` on a CLI subcommand for its input and output options.

## Work with the registry

- `rs exp add --file experiment.json` appends a run. Use the example under `research/registry/experiments/` as a schema guide.
- `rs claim show CLAIM-L1-001` resolves the claim and its evidence. `rs cite CLAIM-L1-001 --audit` checks the citation against its current status.
- `rs freshness` checks tracked source hashes and derived views. Review changed sources before publishing new hashes.
- `rs plan next` lists actionable tasks. `weekly_review.py --status` reports consecutive weeks from dated receipts.
- `research/tools/research_query.py` reads one UTF-8 JSON object from stdin and returns JSON. Try `{"action":"preflight","text":"engine"}`. This is a transport-independent bridge.

Replace the sample registry and documents to start a separate workspace. Keep reports, experiment IDs, source hashes, claim status and evidence relationships in sync. The original project's cloud trial and experiment-specific run adapters require separate integration.

## MCP access

Install the optional adapter with `python -m pip install -r requirements-mcp.txt`.
Add a local stdio server to your MCP client using your Python executable as
`command` and the absolute path to `research/tools/research_mcp.py` as the sole entry in
`args`. It exposes a read-only `research_query` tool. For example, call it with
`{"action":"preflight","text":"engine"}` to check related experiments and citations.

[MIT License](LICENSE)
