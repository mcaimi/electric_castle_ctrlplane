# electric_castle control plane

Backend-for-frontend for one or more electric_castle managers. A small FastAPI server
(`ec-ctrlplane`) proxies the electric_castle REST API under `/ui-api/backends/{id}/...`,
injecting each backend's API key server-side, and serves the web UI from
[electric_castle_ui](../electric_castle_ui) on the same origin.

## Run

```bash
cp config.example.toml config.toml        # one [[backends]] entry per manager, server.ui_dir
export EC_LOCAL_KEY=ec_xxxxxxxx_...        # key referenced by api_key_env
(cd ../electric_castle_ui/web && npm ci && npm run build)   # builds the UI into web/dist
uv run ec-ctrlplane check-config
uv run ec-ctrlplane serve                  # http://127.0.0.1:8900
```

The config path defaults to `$EC_CTRLPLANE_CONFIG`, then `./config.toml`. Without
`server.ui_dir` only the API is served and other paths answer 503 `ui_not_configured`.

## Endpoints

| Path | Purpose |
|---|---|
| `GET /ui-api/backends` | Status of every backend: reachable, ready, version, scopes, key prefix. Never URLs or keys |
| `GET /ui-api/backends/{id}` | One backend's status (`?refresh=1` bypasses the 10s cache) |
| `ANY /ui-api/backends/{id}/api/v1/{path}` | Reverse proxy with the backend's key injected |
| `GET /ui-api/backends/{id}/readyz` | Proxied readiness |
| `GET /healthz` | Liveness |
| `/*` | Web UI from `server.ui_dir`, falling back to `index.html` |

## Develop

| Task | Command |
|---|---|
| Tests / lint / types | `uv run pytest`, `uv run ruff check .`, `uv run mypy src tests` |
| Reload on change | `uv run ec-ctrlplane serve --reload` |

For UI work, run `npm run dev` in `electric_castle_ui/web`: Vite proxies `/ui-api` to :8900.

## License

This project is licensed under the GPLv3 License
