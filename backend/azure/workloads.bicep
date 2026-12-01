param prefix string
param location string = resourceGroup().location
param image string
param frontendOrigin string
@description('Environment variable to Key Vault secret name mapping shared by the API and worker.')
param appSecrets object
param registryServer string = ''
param registryName string = ''

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: '${prefix}-env'
}
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: '${prefix}-vault'
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = if (!empty(registryName)) {
  name: registryName
}
var roles = ['api', 'worker', 'redis']
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = [for role in roles: {
  name: '${prefix}-${role}'
}]
resource pull 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (role, i) in ['api', 'worker']: if (!empty(registryName)) {
  scope: registry
  name: guid(registry.id, identity[i].id, 'acr-pull')
  properties: {
    principalId: identity[i].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}]

var redisFiles = [
  { secret: 'redis-acl', file: 'users.acl' }
  { secret: 'redis-cert', file: 'server.crt' }
  { secret: 'redis-key', file: 'server.key' }
  { secret: 'redis-ca', file: 'ca.crt' }
]

resource redis 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${prefix}-redis'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identity[2].id}': {} } }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: { external: false, transport: 'tcp', targetPort: 6379, exposedPort: 6379 }
      secrets: [for item in redisFiles: {
        name: item.secret
        keyVaultUrl: '${vault.properties.vaultUri}secrets/${item.secret}'
        identity: identity[2].id
      }]
    }
    template: {
      scale: { minReplicas: 1, maxReplicas: 1 }
      containers: [{
        name: 'redis'
        image: 'redis:7.4-alpine'
        args: [
          'redis-server'
          '--port'
          '0'
          '--tls-port'
          '6379'
          '--tls-cert-file'
          '/run/redis-tls/server.crt'
          '--tls-key-file'
          '/run/redis-tls/server.key'
          '--tls-ca-cert-file'
          '/run/redis-tls/ca.crt'
          '--tls-auth-clients'
          'no'
          '--aclfile'
          '/run/redis-tls/users.acl'
          '--save'
          ''
          '--appendonly'
          'no'
          '--maxmemory'
          '256mb'
          '--maxmemory-policy'
          'noeviction'
          '--slowlog-log-slower-than'
          '-1'
          '--latency-monitor-threshold'
          '0'
        ]
        volumeMounts: [{ volumeName: 'redis-tls', mountPath: '/run/redis-tls' }]
        resources: { cpu: json('0.5'), memory: '1Gi' }
      }]
      volumes: [{
        name: 'redis-tls'
        storageType: 'Secret'
        secrets: [for item in redisFiles: { secretRef: item.secret, path: item.file }]
      }]
    }
  }
}

var configuredSecrets = items(union(appSecrets, { REDIS_CA_MOUNT: 'redis-ca' }))
var secretEnvironment = [for item in items(appSecrets): { name: item.key, secretRef: item.value }]
resource apps 'Microsoft.App/containerApps@2024-03-01' = [for (role, i) in ['api', 'worker']: {
  name: '${prefix}-${role}'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identity[i].id}': {} } }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: role == 'api' ? { external: true, transport: 'auto', targetPort: 8000, allowInsecure: false } : null
      registries: empty(registryServer) ? [] : [{ server: registryServer, identity: identity[i].id }]
      secrets: [for item in configuredSecrets: {
        name: item.value
        keyVaultUrl: '${vault.properties.vaultUri}secrets/${item.value}'
        identity: identity[i].id
      }]
    }
    template: {
      scale: { minReplicas: 1, maxReplicas: 1 }
      containers: [{
        name: role
        image: image
        command: role == 'worker' ? ['python', '-m', 'pms_worker'] : null
        env: concat(secretEnvironment, [
          { name: 'AZURE_CLIENT_ID', value: identity[i].properties.clientId }
          { name: 'PMS_SERVICE_BUS_NAMESPACE', value: '${prefix}-bus.servicebus.windows.net' }
          { name: 'PMS_BACKGROUND_WORKER', value: role == 'worker' ? '1' : '0' }
          { name: 'PMS_BACKGROUND_READS', value: '1' }
          { name: 'PMS_MEWS_WEBSOCKET', value: '0' }
          { name: 'PMS_REDIS_CA_FILE', value: '/run/redis-ca/ca.crt' }
          { name: 'FRONTEND_ORIGIN', value: frontendOrigin }
          { name: 'COOKIE_SECURE', value: 'true' }
        ])
        volumeMounts: [{ volumeName: 'redis-ca', mountPath: '/run/redis-ca' }]
        resources: { cpu: json('0.5'), memory: '1Gi' }
      }]
      volumes: [{
        name: 'redis-ca'
        storageType: 'Secret'
        secrets: [{ secretRef: 'redis-ca', path: 'ca.crt' }]
      }]
    }
  }
  dependsOn: [redis, pull]
}]

output apiUrl string = 'https://${apps[0].properties.configuration.ingress.fqdn}'
