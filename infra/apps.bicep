param location string
param environmentId string
param identityId string
param apiName string
param workerName string
param registryServer string
param image string
param side string
param operatorCidr string
param environmentVariables array
@secure()
param apiToken string
@secure()
param approvalToken string

resource apps 'Microsoft.App/containerApps@2024-03-01' = [for kind in ['api', 'worker']: {
  name: kind == 'api' ? apiName : workerName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    managedEnvironmentId: environmentId
    configuration: {
      activeRevisionsMode: 'Single'
      secrets: [
        {
          name: 'api-token'
          value: apiToken
        }
        {
          name: 'approval-token'
          value: approvalToken
        }
      ]
      registries: [
        {
          server: registryServer
          identity: identityId
        }
      ]
      ingress: kind == 'api' ? {
        external: true
        targetPort: 8080
        transport: 'http'
        allowInsecure: false
        ipSecurityRestrictions: [
          {
            name: 'operator'
            ipAddressRange: operatorCidr
            action: 'Allow'
          }
        ]
      } : null
    }
    template: {
      containers: [
        {
          name: kind
          image: image
          command: [
            'python'
            '-m'
            'credit_review'
            'azure'
          ]
          args: concat(['--region', side, kind], kind == 'api' ? ['--host', '0.0.0.0', '--port', '8080'] : [])
          env: concat(environmentVariables, [
            {
              name: 'API_TOKEN'
              secretRef: 'api-token'
            }
            {
              name: 'APPROVAL_TOKEN'
              secretRef: 'approval-token'
            }
          ])
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
        }
      ]
      scale: {
        minReplicas: side == 'a' ? 1 : 0
        maxReplicas: 1
      }
    }
  }
}]
