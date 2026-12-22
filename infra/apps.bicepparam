using './apps.bicep'

var settings = json(readEnvironmentVariable('CREDIT_REVIEW_APP_SETTINGS'))
param location = settings.location
param environmentId = settings.environmentId
param identityId = settings.identityId
param apiName = settings.apiName
param workerName = settings.workerName
param registryServer = settings.registryServer
param image = settings.image
param side = settings.side
param operatorCidr = settings.operatorCidr
param environmentVariables = settings.environmentVariables
param apiToken = readEnvironmentVariable('API_TOKEN')
param approvalToken = readEnvironmentVariable('APPROVAL_TOKEN')
