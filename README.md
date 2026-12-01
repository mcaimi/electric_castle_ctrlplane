# Electric Castle Manager Control Plane API

Backend-for-frontend for one or more electric_castle managers. A small FastAPI server
(`ec-ctrlplane`) proxies the electric_castle REST API under `/ui-api/backends/{id}/...`,
injecting each backend's API key server-side, and serves the web UI from
[electric_castle_ui](https://github.com/mcaimi/electric_castle_ui) on the same origin.

## Architecture

```
 browser ── same origin ──▶  ec-ctrlplane (FastAPI)                       ──▶  electric_castle (node A)
  (SPA)                       /            → static UI (server.ui_dir)    ──▶  electric_castle (node B)
                              /ui-api/…    → backend registry + proxy     ──▶  …
                              /healthz     → liveness                         (Bearer ec_* key per node)
```

electric_castle has no CORS and authenticates every call with a `Bearer ec_*` key, so a browser
cannot call it directly from another origin, and the keys should not reach the browser anyway.
The control plane solves both: the SPA only talks to its own origin, and the control plane
holds one key per backend and adds it to every forwarded request.

- **Multiple backends.** `config.toml` lists N electric_castle managers (`[[backends]]`), each
  with its own URL, key and timeout. Each gets a dedicated `httpx.AsyncClient`.
- **Transparent proxy.** `/ui-api/backends/{id}/api/v1/{path}` maps one-to-one onto the
  backend's `/api/v1/{path}`. The client's `Authorization`, cookies, `Origin`/`Referer` and
  hop-by-hop headers are dropped, the backend's key is injected, and the query string and body
  are forwarded unchanged. Responses stream back with the original status and body;
  `Set-Cookie` and `WWW-Authenticate` are stripped and `Location` is rewritten to the proxied
  path.
- **Status and scope discovery.** `GET /ui-api/backends` reports, per backend, whether it is
  reachable (`/readyz`), its version (`info.version` from `openapi.json`) and the scopes of the
  configured key. There is no whoami endpoint, so the key's scopes are probed with
  `GET /api/v1/api-keys`: 200 means `admin`, a 403 carries `granted_scopes`, which are
  expanded down the hierarchy (`admin` ⊃ `write` ⊃ `read`), and a 401 means the key was
  rejected. Results are cached for 10s per backend. The UI uses the scopes to hide actions the
  key cannot perform. URLs and keys are never exposed; only the public 8-hex key prefix is,
  so the UI can mark the console's own key in the API-key list.
- **Static UI.** When `server.ui_dir` points at a built `electric_castle_ui/web/dist`, every
  non-API path is served from it, falling back to `index.html` for client-side routes.
  Rebuilding the UI takes effect without a restart. Without `ui_dir`, only the API is served.
- **Stateless.** Apart from the 10s status cache there is no state, so several replicas can
  run behind a load balancer.
- **Errors** use the electric_castle envelope `{"error": {"code", "message", "details"}}`:

  | Status | Code | Cause |
  |---|---|---|
  | 404 | `backend_not_found` | Unknown backend id |
  | 502 | `backend_unreachable` | Connection to the backend failed |
  | 504 | `backend_timeout` | Backend exceeded `timeout_s` |
  | 503 | `backend_misconfigured` | The backend's API key could not be resolved |
  | 503 | `ui_not_configured` / `ui_not_built` | No `ui_dir`, or no `index.html` in it |

### Source layout

| File | Contents |
|---|---|
| `src/ec_ctrlplane/cli.py` | `ec-ctrlplane serve` and `check-config` (typer) |
| `src/ec_ctrlplane/config.py` | `config.toml` model: `[server]` and `[[backends]]`, key resolution |
| `src/ec_ctrlplane/backends.py` | Backend registry, HTTP clients, status and scope probe |
| `src/ec_ctrlplane/proxy.py` | `/ui-api` routes and the reverse proxy |
| `src/ec_ctrlplane/app.py` | App factory: routers, `/healthz`, static UI with `index.html` fallback |
| `src/ec_ctrlplane/asgi.py` | uvicorn factory, reads `$EC_CTRLPLANE_CONFIG` |

## Endpoints

| Path | Purpose |
|---|---|
| `GET /ui-api/backends` | Status of every backend: reachable, ready, version, scopes, key prefix. Never URLs or keys |
| `GET /ui-api/backends/{id}` | One backend's status (`?refresh=1` bypasses the 10s cache) |
| `ANY /ui-api/backends/{id}/api/v1/{path}` | Reverse proxy with the backend's key injected |
| `GET /ui-api/backends/{id}/readyz` | Proxied readiness |
| `GET /healthz` | Liveness |
| `/*` | Web UI from `server.ui_dir`, falling back to `index.html` |

## Configuration

Copy `config.example.toml` to `config.toml`. The config path is `--config`, then
`$EC_CTRLPLANE_CONFIG`, then `./config.toml`.

```toml
[server]
host = "127.0.0.1"                       # 0.0.0.0 to listen on all interfaces
port = 8900
ui_dir = "../electric_castle_ui/web/dist" # optional; unset serves only the API

[[backends]]
id = "local"                             # lowercase slug, used in URLs
name = "Local GPU host"
url = "http://localhost:8800"
api_key_env = "EC_LOCAL_KEY"             # or api_key_file = "...", or api_key = "..." (inline)
timeout_s = 10
```

The key is read from `api_key_env`, then `api_key_file`, then the inline `api_key`
(discouraged). A backend whose key cannot be resolved still appears in the status list with an
error, and its API calls answer 503 `backend_misconfigured`. `ec-ctrlplane check-config`
validates the file, resolves every key and checks that `ui_dir` contains a built UI.

## Deploy

> **Security:** the control plane does not authenticate users. Anyone who can reach it acts
> with the scopes of the configured backend keys. Expose it only on a trusted network, or put an
> authenticating reverse proxy (OAuth2 proxy, SSO gateway, mTLS) in front of it. Use keys with
> only the scopes you need, for example `read` for a view-only console.

### From source

Serves both the UI and the API from one process.

```bash
cp config.example.toml config.toml        # one [[backends]] entry per manager, server.ui_dir
export EC_LOCAL_KEY=ec_xxxxxxxx_...        # key referenced by api_key_env
(cd ../electric_castle_ui/web && npm ci && npm run build)   # builds the UI into web/dist
uv run ec-ctrlplane check-config
uv run ec-ctrlplane serve                  # http://127.0.0.1:8900
```

`serve` accepts `--config`, `--host` and `--port` to override the config file.

### Container

```bash
podman build -t ec-ctrlplane -f Containerfile .
podman run -d --name ctrlplane -p 8900:8900 \
  -v ./config.toml:/config/config.toml:ro,Z \
  -e EC_LOCAL_KEY=ec_xxxxxxxx_... ec-ctrlplane
```

Two stages: uv installs the locked dependencies and the package into a virtualenv, then a slim
Python image runs `ec-ctrlplane serve` on :8900 as an unprivileged user (any UID works).
The image contains no configuration or keys:

- Mount `config.toml` at `/config/config.toml` (or point `$EC_CTRLPLANE_CONFIG` elsewhere).
- Pass keys as the env vars named by `api_key_env`, or mount them as files named by
  `api_key_file`. Relative paths resolve against `/config`.
- The server always listens on `0.0.0.0:8900` inside the container. `server.host` and
  `server.port` are ignored, and you change the published port with `-p`.
- Leave `server.ui_dir` unset when the UI runs in its own container (the electric_castle_ui
  image proxies `/ui-api` here). To serve the UI from this container instead, mount a built
  `web/dist` and set `ui_dir` to that path.
- Use `GET /healthz` for liveness and readiness probes.
- Override the base images with `--build-arg PYTHON_IMAGE=...` and `--build-arg UV_IMAGE=...`.

### Container, with the UI image

The electric_castle_ui image serves the static UI with nginx and proxies `/ui-api/` to the
control plane, so the two can be scaled and upgraded separately. Run both on a shared network
and publish only the UI:

```bash
(cd ../electric_castle_ui && podman build -t ec-ui -f Containerfile .)
podman network create ec
podman run -d --name ctrlplane --network ec \
  -v ./config.toml:/config/config.toml:ro,Z \
  -e EC_LOCAL_KEY=ec_xxxxxxxx_... ec-ctrlplane
podman run -d --name ec-ui --network ec -p 8080:8080 \
  -e EC_CTRLPLANE_URL=http://ctrlplane:8900 ec-ui      # UI on http://<host>:8080
```

Backends must be reachable from inside the container: use their routable address in
`url`, not `localhost`.

### Kubernetes / OpenShift

Keep `config.toml` in a ConfigMap and the keys in a Secret. The control plane needs only a
cluster-internal Service; expose the UI (or the control plane itself, if it serves the UI)
through an Ingress or Route, ideally behind your SSO proxy.

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: ec-ctrlplane
data:
  config.toml: |
    [[backends]]
    id = "gpu-a"
    name = "GPU node A"
    url = "http://gpu-a.example:8800"
    api_key_env = "EC_GPU_A_KEY"
---
apiVersion: v1
kind: Secret
metadata:
  name: ec-ctrlplane-keys
stringData:
  EC_GPU_A_KEY: ec_xxxxxxxx_...
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ec-ctrlplane
spec:
  replicas: 1
  selector:
    matchLabels: { app: ec-ctrlplane }
  template:
    metadata:
      labels: { app: ec-ctrlplane }
    spec:
      containers:
        - name: ec-ctrlplane
          image: registry.example.com/ec-ctrlplane:latest
          ports: [{ containerPort: 8900 }]
          envFrom: [{ secretRef: { name: ec-ctrlplane-keys } }]
          volumeMounts: [{ name: config, mountPath: /config, readOnly: true }]
          readinessProbe: { httpGet: { path: /healthz, port: 8900 } }
          livenessProbe:  { httpGet: { path: /healthz, port: 8900 } }
          securityContext:
            allowPrivilegeEscalation: false
            runAsNonRoot: true
            readOnlyRootFilesystem: true
            capabilities: { drop: [ALL] }
      volumes:
        - name: config
          configMap: { name: ec-ctrlplane }
---
apiVersion: v1
kind: Service
metadata:
  name: ec-ctrlplane
spec:
  selector: { app: ec-ctrlplane }
  ports: [{ port: 8900, targetPort: 8900 }]
```

Point the UI Deployment at it with `EC_CTRLPLANE_URL=http://ec-ctrlplane:8900` (see the
electric_castle_ui README). The config is read at startup, so restart the pods after
changing the ConfigMap or Secret.

## Develop

| Task | Command |
|---|---|
| Tests / lint / types | `uv run pytest`, `uv run ruff check .`, `uv run mypy src tests` |
| Reload on change | `uv run ec-ctrlplane serve --reload` |

For UI work, run `npm run dev` in `electric_castle_ui/web`: Vite proxies `/ui-api` to :8900.

## License

This project is licensed under the GPLv3 License
