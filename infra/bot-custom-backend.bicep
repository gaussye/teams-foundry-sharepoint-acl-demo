targetScope = 'resourceGroup'

@description('Azure Container Apps environment resource ID hosting the custom Teams Bot backend.')
param containerAppsEnvironmentId string

@description('Container image for bot_app/teams_bot.py (e.g. ypyregistry.azurecr.io/teams-acl-bot:v1).')
param containerImage string

@description('Deployment location (westus recommended to colocate with Search and Storage).')
param location string = 'westus'

@description('Container App name for the Scheme A custom Teams Bot backend.')
param botBackendAppName string = 'teams-acl-demo-bot-backend'

@description('Existing Azure AI Search endpoint.')
param searchEndpoint string = 'https://search-service-ypy2.search.windows.net'

@description('Existing Foundry Knowledge Base name.')
param kbName string = 'teams-acl-demo-sp-native-kb'

@description('Private Storage Account name storing Knowledge Store normalized_images.')
param imageStorageAccountName string = 'strorageypytest'

@description('Private Blob container name for Knowledge Store file projections.')
param imageStorageContainerName string = 'native-prod-images'

@description('Foundry Azure OpenAI endpoint for grounded answer generation.')
param foundryOpenAiEndpoint string = 'https://admin-3283-resource.openai.azure.com'

@description('Chat model deployment name.')
param chatDeployment string = 'gpt-4.1-mini'

@description('Existing Azure Bot Service resource name to repoint to the custom backend.')
param existingBotName string = 'teams-acl-demo-sp-native-bot'

@description('Entra App ID of the existing Azure Bot Service.')
param botAppClientId string

@description('Entra Tenant ID.')
param tenantId string

@description('Existing Azure AI Search service SystemAssigned Managed Identity principal ID (for Storage Blob Data Contributor).')
param searchServicePrincipalId string = ''

resource storageAccount 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: imageStorageAccountName
}

resource botBackend 'Microsoft.App/containerApps@2024-03-01' = {
  name: botBackendAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: containerAppsEnvironmentId
    configuration: {
      ingress: {
        external: true
        targetPort: 8000
        transport: 'http'
      }
    }
    template: {
      containers: [
        {
          name: 'teams-acl-bot'
          image: containerImage
          env: [
            { name: 'SEARCH_ENDPOINT', value: searchEndpoint }
            { name: 'KB_NAME', value: kbName }
            { name: 'IMAGE_STORAGE_ACCOUNT', value: imageStorageAccountName }
            { name: 'IMAGE_STORAGE_CONTAINER', value: imageStorageContainerName }
            { name: 'FOUNDRY_OPENAI_ENDPOINT', value: foundryOpenAiEndpoint }
            { name: 'CHAT_DEPLOYMENT', value: chatDeployment }
            { name: 'USE_LIVE_FOUNDRY_CHAT', value: 'true' }
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 3
      }
    }
  }
}

// Least-privilege RBAC: Bot backend only reads projected images from private Blob Storage.
var blobReaderRoleId = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
)

resource botBlobReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storageAccount.id, botBackend.id, blobReaderRoleId)
  scope: storageAccount
  properties: {
    principalId: botBackend.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobReaderRoleId
  }
}

// Search Service Managed Identity writes normalized_images via Knowledge Store file projections.
var blobContributorRoleId = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
)

resource searchBlobContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(searchServicePrincipalId)) {
  name: guid(storageAccount.id, searchServicePrincipalId, blobContributorRoleId)
  scope: storageAccount
  properties: {
    principalId: searchServicePrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobContributorRoleId
  }
}

output botBackendMessagingEndpoint string = 'https://${botBackend.properties.configuration.ingress.fqdn}/api/messages'
output botBackendPrincipalId string = botBackend.identity.principalId
output botUpdateReference object = {
  botName: existingBotName
  msaAppId: botAppClientId
  msaAppTenantId: tenantId
  newEndpoint: 'https://${botBackend.properties.configuration.ingress.fqdn}/api/messages'
}
