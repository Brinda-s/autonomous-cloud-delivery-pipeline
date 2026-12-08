// Azure footprint for the delivery pipeline:
//   ACR (images) + Container Apps env + one Container App per stage
//   + a storage account holding deployctl's release registry and audit log.
//
// Deploy in two phases (see scripts/bootstrap-azure.sh): first with
// deployApps=false to create the registry, push a bootstrap image, then
// deployApps=true so every app starts from a real image.

targetScope = 'resourceGroup'

@maxLength(6)
param prefix string = 'acdp'
param location string = resourceGroup().location
param environments array = [ 'dev', 'staging', 'production' ]
param deployApps bool = true
param initialImage string = ''

@description('Object ID of the GitHub Actions service principal (OIDC). Leave empty to skip role assignments.')
param deployerPrincipalId string = ''

@description('Days every version of the audit log and release state is kept immutable (WORM).')
param auditRetentionDays int = 400

@description('Lock the retention policy. Irreversible: nobody, including subscription owners, can shorten it afterwards.')
param lockAuditRetention bool = false

var suffix = uniqueString(resourceGroup().id)
var roles = {
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  acrPush: '8311e382-0749-4cb8-b61a-304f252e45ec'
  contributor: 'b24988ac-6180-42a0-ab88-20f7382dd24c'
  blobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  keyVaultCryptoUser: '12338af0-0e69-4776-bea7-57ae8d297424' // sign/verify only; cannot export or delete keys
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: '${prefix}acr${suffix}'
  location: location
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${prefix}-logs'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource appsEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${prefix}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

resource pullIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${prefix}-acr-pull'
  location: location
}

resource pullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, pullIdentity.id, roles.acrPull)
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
    principalId: pullIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource apps 'Microsoft.App/containerApps@2024-03-01' = [for envName in environments: if (deployApps) {
  name: '${prefix}-${envName}'
  location: location
  tags: { stage: envName }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${pullIdentity.id}': {} }
  }
  properties: {
    managedEnvironmentId: appsEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
      }
      registries: [ { server: acr.properties.loginServer, identity: pullIdentity.id } ]
    }
    template: {
      containers: [
        {
          name: 'model'
          image: initialImage
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: [ { name: 'DEPLOY_ENV', value: envName } ]
          probes: [
            { type: 'Liveness', httpGet: { path: '/health/live', port: 8000 }, periodSeconds: 10 }
            { type: 'Readiness', httpGet: { path: '/health/ready', port: 8000 }, periodSeconds: 5 }
          ]
        }
      ]
      scale: {
        minReplicas: envName == 'production' ? 1 : 0
        maxReplicas: envName == 'production' ? 5 : 2
      }
    }
  }
  dependsOn: [ pullRole ]
}]

resource stateAccount 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: '${prefix}state${suffix}'
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false // Entra ID (OIDC) auth only
    minimumTlsVersion: 'TLS1_2'
    // Version-level WORM: each write creates a new blob version, and every version
    // is immutable for auditRetentionDays - history cannot be edited or deleted.
    immutableStorageWithVersioning: {
      enabled: true
      immutabilityPolicy: {
        immutabilityPeriodSinceCreationInDays: auditRetentionDays
        state: lockAuditRetention ? 'Locked' : 'Unlocked'
        allowProtectedAppendWrites: false
      }
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: stateAccount
  name: 'default'
  properties: {
    isVersioningEnabled: true // every audit-log write is retained as a blob version
    deleteRetentionPolicy: { enabled: true, days: 90 }
  }
}

resource stateContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'deployctl'
}

// ---- audit signing key -----------------------------------------------------
// Checkpoints of the audit log are signed here. The private key never leaves the
// vault, so whoever can write to storage still cannot forge a checkpoint.
resource auditVault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: '${prefix}kv${suffix}'
  location: location
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enablePurgeProtection: true
    softDeleteRetentionInDays: 90
  }
}

resource auditSigningKey 'Microsoft.KeyVault/vaults/keys@2023-07-01' = {
  parent: auditVault
  name: 'audit-signing'
  properties: {
    kty: 'RSA'
    keySize: 3072
    keyOps: [ 'sign', 'verify' ]
  }
}

// ---- permissions for the GitHub Actions identity ---------------------------
resource deployerAcrPush 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployerPrincipalId)) {
  name: guid(acr.id, deployerPrincipalId, roles.acrPush)
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPush)
    principalId: deployerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource deployerContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployerPrincipalId)) {
  name: guid(resourceGroup().id, deployerPrincipalId, roles.contributor)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.contributor)
    principalId: deployerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource deployerBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployerPrincipalId)) {
  name: guid(stateAccount.id, deployerPrincipalId, roles.blobDataContributor)
  scope: stateAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobDataContributor)
    principalId: deployerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource deployerSigner 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployerPrincipalId)) {
  name: guid(auditVault.id, deployerPrincipalId, roles.keyVaultCryptoUser)
  scope: auditVault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.keyVaultCryptoUser)
    principalId: deployerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output stateStorageAccount string = stateAccount.name
output appNamePrefix string = prefix
output auditKeyVault string = auditVault.name
