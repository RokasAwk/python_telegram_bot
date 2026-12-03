# Terraform — python-tg-bot infrastructure

Infrastructure-as-code for the GCP resources the bot's CI/CD relies on
(`.github/workflows/ci.yml`). All of it already exists in project
`project-048c89b2-4501-41c9-bc3` and was created by hand; this config **adopts**
it. Adoption (bootstrap + `import`) was completed on 2026-12-02; all resources
now live in the remote state in GCS.

## What is managed

| File | Resources |
|------|-----------|
| `apis.tf` | Enabled project services (Artifact Registry, Compute, IAM, IAP, OS Login, Secret Manager, STS, Storage) |
| `artifact_registry.tf` | `python-tg-bot` Docker repo + reader/writer bindings |
| `iam.tf` | `github-deployer` and `python-tg-bot-vm` service accounts, project roles, VM-scoped roles |
| `workload_identity.tf` | `github-pool` pool, `github-provider` OIDC provider, branch-scoped impersonation binding |
| `compute.tf` | Bot VM, its boot disk, and the IAP-only SSH firewall rule |
| `secrets.tf` | Empty Secret Manager secret for the bot's `.env`, readable only by the VM service account |
| `startup.sh.tftpl` | VM startup script: installs Docker and root's Artifact Registry login if missing, refreshes `.env` |
| `state_bucket.tf` | GCS bucket for Terraform remote state |

Not managed: GCP-default firewall rules, default service accounts/agents, the
*values* of the bot's secrets (see "Bot secrets"), and the DNS/Telegram side.

Hardening done by hand on 2026-12-02 (outside Terraform, keep it that way):
`default-allow-rdp` and `default-allow-http` (both open to `0.0.0.0/0`) were
deleted, `default-allow-ssh` stays disabled, and the unused default compute SA
(`<project-number>-compute@developer.gserviceaccount.com`) had a stray
`roles/artifactregistry.serviceAgent` binding removed. The VM carries no
network tags, so the only internet ingress is IAP SSH (`allow-iap-ssh`). Don't
re-add the `http-server` / `https-server` tags.

## Prerequisites

- Terraform >= 1.5
- `gcloud auth application-default login` as a user with `roles/owner` (or
  equivalent) on the project

## First-time bootstrap

> **Already done (2026-12-02).** Kept for reference, e.g. recreating the setup
> in a new project. The one-time `imports.tf` was removed after adoption;
> restore it from git history (`git show 3be61a7:infra/terraform/imports.tf`)
> if the resources ever need to be re-adopted.

The state bucket must exist before the `gcs` backend can be used, but the
bucket itself is created by this config. So the first apply runs against a
temporary **local** backend, and the state is migrated into the bucket after.

`terraform init -backend=false` is *not* enough here: `plan`/`apply` still see
the `backend "gcs" {}` block in `versions.tf` and fail with
`Backend initialization required`. A `*_override.tf` file swaps the backend
to `local` instead (it is gitignored).

```sh
cd infra/terraform

# 1. Temporarily override the backend to local, then create just the bucket
#    (and import its API). Expect: 1 to import, 1 to add.
cat > backend_override.tf <<'EOF'
terraform {
  backend "local" {}
}
EOF
terraform init -reconfigure
terraform apply \
  -target=google_project_service.storage \
  -target=google_storage_bucket.tfstate

# 2. Remove the override, switch to the GCS backend and migrate the local
#    state into the bucket. Answer "yes" when asked to copy existing state.
#    The override MUST be deleted first, or the backend stays local.
rm backend_override.tf
terraform init -migrate-state -backend-config=backend.hcl

# 3. Adopt everything else. Review the plan: it should be all imports,
#    with no create/update/replace except google_project_service.iam.
terraform plan
terraform apply
```

The override must be written on multiple lines: HCL rejects a nested block on
a single line (`terraform { backend "local" {} }` is a syntax error, and
Terraform silently falls back to the `gcs` backend and prompts for a bucket).

### Verify

```sh
gcloud storage ls gs://project-048c89b2-4501-41c9-bc3-tfstate/python-tg-bot/  # default.tfstate
grep -A1 '"backend"' .terraform/terraform.tfstate                            # "type": "gcs"
terraform state list | wc -l                                                  # 24
terraform plan                                                                # No changes.
```

After a clean apply, delete `imports.tf` and the leftover local
`terraform.tfstate`, then commit.

## Auth

The Google provider uses Application Default Credentials, which are separate
from `gcloud auth login`. Run once, choosing the project-owner account:

```sh
gcloud auth application-default login
```

Alternatively, for a single run:
`GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token) terraform plan`.

## Day-to-day

```sh
terraform init -backend-config=backend.hcl   # first checkout on a new machine
terraform plan
terraform apply
```

Application deploys still happen through GitHub Actions, not Terraform — CI
builds the image, pushes it to Artifact Registry, and restarts the container on
the VM over IAP SSH.

## Bot secrets

Secret Manager secret `python-tg-bot-env` holds the whole `.env` and is the
source of truth. The startup script writes it to `/opt/python-tg-bot/.env` on
every boot and every CI deploy, so manual edits on the VM get overwritten.

Upload a new version (from the VM's current file, without touching local disk):

```sh
gcloud compute ssh instance-20260821-030618 --zone us-central1-a \
  --tunnel-through-iap --command "sudo cat /opt/python-tg-bot/.env" |
  gcloud secrets versions add python-tg-bot-env --data-file=-
```

To rotate a key, add a version with the new content, then re-run the latest
deploy on `main`. Keep a copy in a password manager too: the secret is lost if
the project is.

## Rebuilding the VM

After Terraform creates a new VM:

1. Wait for the script: `sudo journalctl -u google-startup-scripts`.
2. Restore `/opt/python-tg-bot/data/` (notes database) from a backup, if any.
3. Re-run the latest deploy on `main` in GitHub Actions.

## Caveats

- Keep the startup script under `metadata`. Moving it to the
  `metadata_startup_script` argument makes Terraform replace the VM.
- **`google_project_service.iam`** is not returned by `gcloud services list
  --enabled` today, so the first plan shows it as an addition. Enabling
  `iam.googleapis.com` is expected and required.
- The VM's `metadata["ssh-keys"]` and `attached_disk` are ignored
  (`lifecycle.ignore_changes`) because `gcloud compute ssh` rewrites ephemeral
  keys on every deploy.
- The boot disk ignores `image`/`snapshot` changes so a newer source image
  never forces disk recreation.
- If a `terraform plan` after import wants to *replace* the instance or disk,
  stop and reconcile the offending attribute in `compute.tf` instead of
  applying.

## Keeping CI in sync

`terraform output` prints the values used in `.github/workflows/ci.yml`:
`artifact_registry_image`, `deploy_service_account_email`,
`workload_identity_provider`, `vm_name`, `vm_zone`.
