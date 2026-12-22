@minLength(3)
@maxLength(8)
param prefix string
param regionA string
param regionB string
param cosmosWitnessRegion string = ''
param taskhub string = 'creditreview'

module a 'regional.bicep' = {
  name: 'region-a'
  params: {
    prefix: prefix
    location: regionA
    side: 'a'
    taskhub: taskhub
    createHub: true
  }
}

module b 'regional.bicep' = {
  name: 'region-b'
  params: {
    prefix: prefix
    location: regionB
    side: 'b'
    taskhub: taskhub
    createHub: false
  }
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: '${replace(prefix, '-', '')}${uniqueString(resourceGroup().id)}'
  location: regionA
  sku: {
    name: 'Premium'
  }
  properties: {
    adminUserEnabled: false
  }
}

resource registryReplica 'Microsoft.ContainerRegistry/registries/replications@2023-07-01' = {
  parent: registry
  name: regionB
  location: regionB
  properties: {}
}

resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' = {
  name: '${prefix}-${uniqueString(resourceGroup().id)}'
  location: regionA
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    disableLocalAuth: true
    enableMultipleWriteLocations: false
    enableAutomaticFailover: true
    consistencyPolicy: {
      defaultConsistencyLevel: 'Strong'
    }
    locations: concat([
      {
        locationName: regionA
        failoverPriority: 0
      }
      {
        locationName: regionB
        failoverPriority: 1
      }
    ], empty(cosmosWitnessRegion) ? [] : [
      {
        locationName: cosmosWitnessRegion
        failoverPriority: 2
      }
    ])
  }
}

resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-05-15' = {
  parent: cosmos
  name: 'creditreview'
  properties: {
    resource: {
      id: 'creditreview'
    }
  }
}

resource runs 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-05-15' = {
  parent: database
  name: 'runs'
  properties: {
    resource: {
      id: 'runs'
      partitionKey: {
        paths: [
          '/runId'
        ]
        kind: 'Hash'
      }
    }
    options: {
      throughput: 400
    }
  }
}

output inventory object = {
  a: a.outputs.inventory
  b: b.outputs.inventory
  registryId: registry.id
  registryName: registry.name
  registryServer: registry.properties.loginServer
  cosmosId: cosmos.id
  cosmosName: cosmos.name
  cosmosEndpoint: cosmos.properties.documentEndpoint
  cosmosLocations: concat([regionA, regionB], empty(cosmosWitnessRegion) ? [] : [cosmosWitnessRegion])
  taskhub: taskhub
}
