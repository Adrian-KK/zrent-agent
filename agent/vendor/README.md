# ZRent OpenCode Runtime

The rental assistant runs on [OpenCode 2.4.1](https://github.com/anomalyco/opencode/tree/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9). The setup scripts fetch that pinned upstream commit and apply the [ZRent overlay](opencode-overlay/). Upstream OpenCode is distributed under the MIT license.

ZRent mode loads the rental tool and skill allowlist, restricts workspace discovery and coding tools, and ends an agent turn when a renter confirmation card is ready. The agent resumes from the request status recorded by the backend.

## Install

Use Git and Bun 1.4.4. The setup scripts apply the overlay, install locked dependencies and run the relevant upstream regression tests. From the repository root, run the command for your platform.

```powershell
.\agent\vendor\setup-opencode.ps1
```

```bash
bash ./agent/vendor/setup-opencode.sh
```

## Connect to the local API

In the OpenCode process environment, set `ZRENT_MODE=1`, `ZRENT_BACKEND_URL=http://127.0.0.1:8000`, `ZRENT_SERVICE_TOKEN` to the same local value as the API and `OPENCODE_PASSWORD` to a local password. Supply `OPENCODE_CONFIG_CONTENT` with the model and provider configuration. Keep provider credentials in your environment.

```bash
cd agent/vendor/opencode/packages/cli
bun src/index.ts serve --hostname 127.0.0.1 --port 4096
```

In `backend/.env`, set `ZRENT_OPENCODE_URL=http://127.0.0.1:4096` and `ZRENT_OPENCODE_PASSWORD` to the OpenCode password, then start the [local API](../../README.md#run-locally). Enable facilities on both processes when configuring the optional calendar integration.
