param prefix string
param location string
param side string
param taskhub string
param createHub bool

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${prefix}-${side}-runtime'
  location: location
}

resource scheduler 'Microsoft.DurableTask/schedulers@2026-07-01-preview' = {
  name: '${prefix}-${side}-dts'
  location: location
  properties: {
    ipAllowlist: []
    publicNetworkAccess: 'Enabled'
    sku: {
      name: 'Dedicated'
      capacity: 1
    }
  }
}

resource hub 'Microsoft.DurableTask/schedulers/taskHubs@2026-07-01-preview' = if (createHub) {
  parent: scheduler
  name: taskhub
  properties: {}
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: '${replace(prefix, '-', '')}${side}${uniqueString(resourceGroup().id)}'
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource obligors 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'obligors'
  properties: {
    publicAccess: 'None'
  }
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${prefix}-${side}-logs'
  location: location
  properties: {
    retentionInDays: 30
    sku: {
      name: 'PerGB2018'
    }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${prefix}-${side}-insights'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
  }
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${prefix}-${side}-env'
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

output inventory object = {
  location: location
  identityId: identity.id
  clientId: identity.properties.clientId
  principalId: identity.properties.principalId
  schedulerId: scheduler.id
  storageId: storage.id
  storageName: storage.name
  storageEndpoint: storage.properties.primaryEndpoints.blob
  environmentId: environment.id
  insightsId: insights.id
  workspaceId: logs.properties.customerId
  apiName: '${prefix}-${side}-api'
  workerName: '${prefix}-${side}-worker'
}
