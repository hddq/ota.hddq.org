# ota.hddq.org

Central OTA metadata host for hddq's Magisk / KernelSU / APatch modules, built from GitHub Releases and published to Cloudflare Pages.

Each configured module is served at:
- `https://ota.hddq.org/<id>/update.json`
- `https://ota.hddq.org/<id>/changelog.md`

## How it works

1. Modules are declared in [`modules.yml`](modules.yml).
2. On push to `master`, daily schedule, manual trigger (`workflow_dispatch`), or cross-repo webhook (`repository_dispatch`), GitHub Actions resolves the latest stable GitHub Release for each module.
3. For each release `.zip`, the builder reads `module.prop` via HTTP `Range` requests (without downloading the full archive) to extract `version` and `versionCode`, writes `<id>/update.json` (with `zipUrl` pointing directly at GitHub Releases) and `<id>/changelog.md`, and deploys `dist/` to Cloudflare Pages.

## Setup

### 1. Cloudflare Pages

Provisioned in `homelab` (`terraform/cloudflare/main.tf`):
- Cloudflare Pages project: `ota-hddq-org` (production branch `main`)
- Custom domain + proxied CNAME: `ota.hddq.org`

### 2. Repository Secrets

Add under **Settings → Secrets and variables → Actions**:

| Secret | Description |
| --- | --- |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API token with **Cloudflare Pages: Edit** permission |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare Account ID |

Optional:
- `GH_READ_TOKEN`: only needed if a private module repository is added to `modules.yml`.

### 3. Triggering from a Module Release Workflow

Create a fine-grained PAT scoped to `hddq/ota.hddq.org` with **Contents: Read and write**, store it as `OTA_DISPATCH_TOKEN` in the module repo, and call `repository_dispatch` after publishing a release:

```yaml
- name: Trigger ota.hddq.org update
  env:
    GH_TOKEN: ${{ secrets.OTA_DISPATCH_TOKEN }}
  run: |
    gh api repos/hddq/ota.hddq.org/dispatches \
      -f event_type=module-released \
      -f "client_payload[repo]=${{ github.repository }}" \
      -f "client_payload[tag]=${{ github.ref_name }}"
```

## Local Development

```bash
nix develop

pytest -v
ruff check src tests

python3 -m ota check --config modules.yml
python3 -m ota build --config modules.yml --output dist
```
