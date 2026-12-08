#!/usr/bin/env bash
# One-time Azure setup. Requires: az CLI (logged in), docker, gh CLI (optional).
#
#   RESOURCE_GROUP=acdp-rg LOCATION=eastus GITHUB_REPO=<owner>/<repo> ./scripts/bootstrap-azure.sh
set -euo pipefail

: "${RESOURCE_GROUP:?set RESOURCE_GROUP}"
: "${LOCATION:=eastus}"
: "${GITHUB_REPO:?set GITHUB_REPO as owner/repo}"
PREFIX="${PREFIX:-acdp}"
SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"

echo "==> Resource group"
az group create -n "$RESOURCE_GROUP" -l "$LOCATION" -o none

echo "==> GitHub OIDC identity (no long-lived secrets)"
APP_ID="$(az ad app create --display-name "${PREFIX}-github-deployer" --query appId -o tsv)"
SP_ID="$(az ad sp create --id "$APP_ID" --query id -o tsv 2>/dev/null || az ad sp show --id "$APP_ID" --query id -o tsv)"
for subject in "ref:refs/heads/main" "environment:dev" "environment:staging" "environment:production" "environment:production-breakglass"; do
  name="gh-$(echo "$subject" | tr ':/' '--')"
  az ad app federated-credential create --id "$APP_ID" --parameters "{
    \"name\": \"$name\",
    \"issuer\": \"https://token.actions.githubusercontent.com\",
    \"subject\": \"repo:${GITHUB_REPO}:${subject}\",
    \"audiences\": [\"api://AzureADTokenExchange\"]
  }" -o none 2>/dev/null || echo "   (federated credential $name already exists)"
done

echo "==> Phase 1: registry, environment, state storage"
az deployment group create -g "$RESOURCE_GROUP" -f infra/main.bicep \
  -p prefix="$PREFIX" deployApps=false deployerPrincipalId="$SP_ID" -o none
ACR_NAME="$(az deployment group show -g "$RESOURCE_GROUP" -n main --query properties.outputs.acrName.value -o tsv)"
STATE_ACCOUNT="$(az deployment group show -g "$RESOURCE_GROUP" -n main --query properties.outputs.stateStorageAccount.value -o tsv)"
AUDIT_KEYVAULT="$(az deployment group show -g "$RESOURCE_GROUP" -n main --query properties.outputs.auditKeyVault.value -o tsv)"

echo "==> Bootstrap image"
python -m model.train --out artifacts
az acr login -n "$ACR_NAME"
docker build --platform linux/amd64 -t "${ACR_NAME}.azurecr.io/iris-classifier:bootstrap" .
docker push "${ACR_NAME}.azurecr.io/iris-classifier:bootstrap"

echo "==> Phase 2: container apps"
az deployment group create -g "$RESOURCE_GROUP" -f infra/main.bicep \
  -p prefix="$PREFIX" deployApps=true deployerPrincipalId="$SP_ID" \
     initialImage="${ACR_NAME}.azurecr.io/iris-classifier:bootstrap" -o none

cat <<EOF

Done. Configure the GitHub repo:

  Secrets:   AZURE_CLIENT_ID=$APP_ID
             AZURE_TENANT_ID=$TENANT_ID
             AZURE_SUBSCRIPTION_ID=$SUBSCRIPTION_ID
  Variables: AZURE_RESOURCE_GROUP=$RESOURCE_GROUP
             ACR_NAME=$ACR_NAME
             STATE_STORAGE_ACCOUNT=$STATE_ACCOUNT
             APP_NAME_PREFIX=$PREFIX
             AUDIT_KEYVAULT=$AUDIT_KEYVAULT
  Environments: dev, staging (required reviewers), production (required reviewers + wait timer),
                production-breakglass (a small on-call reviewer group, no wait timer)

  Publish the audit signing key fingerprint (auditors pin it when verifying bundles):
    DEPLOYCTL_SIGNER=azkv://$AUDIT_KEYVAULT/audit-signing python -m deployctl audit fingerprint

EOF

if command -v gh >/dev/null; then
  read -r -p "Set these on ${GITHUB_REPO} with gh now? [y/N] " answer
  if [[ "$answer" == "y" ]]; then
    gh secret set AZURE_CLIENT_ID -R "$GITHUB_REPO" -b "$APP_ID"
    gh secret set AZURE_TENANT_ID -R "$GITHUB_REPO" -b "$TENANT_ID"
    gh secret set AZURE_SUBSCRIPTION_ID -R "$GITHUB_REPO" -b "$SUBSCRIPTION_ID"
    gh variable set AZURE_RESOURCE_GROUP -R "$GITHUB_REPO" -b "$RESOURCE_GROUP"
    gh variable set ACR_NAME -R "$GITHUB_REPO" -b "$ACR_NAME"
    gh variable set STATE_STORAGE_ACCOUNT -R "$GITHUB_REPO" -b "$STATE_ACCOUNT"
    gh variable set APP_NAME_PREFIX -R "$GITHUB_REPO" -b "$PREFIX"
    gh variable set AUDIT_KEYVAULT -R "$GITHUB_REPO" -b "$AUDIT_KEYVAULT"
    for env in dev staging production production-breakglass; do
      gh api -X PUT "repos/${GITHUB_REPO}/environments/${env}" >/dev/null
    done
    echo "Environments created - add required reviewers to staging, production and production-breakglass in repo Settings > Environments."
  fi
fi
