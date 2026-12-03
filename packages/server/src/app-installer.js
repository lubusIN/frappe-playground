import { validateAppCatalog, validateAppId } from '../../protocol/src/app-catalog.js'
import { isRetryableMicropipError } from './boot.js'
import { fetchBinary } from './filesystem.js'

function bytesToHex(bytes) {
  return [...bytes].map(value => value.toString(16).padStart(2, '0')).join('')
}

export function appById(catalog, appId) {
  validateAppId(appId)
  const app = catalog.apps.find(entry => entry.id === appId)
  if (!app) throw new Error(`App is not available in this build: ${appId}`)
  return app
}

export async function verifyArchive(archive, expectedSha256, cryptoApi = globalThis.crypto) {
  if (!cryptoApi?.subtle) throw new Error('Web Crypto is unavailable; app archive cannot be verified.')
  const digest = await cryptoApi.subtle.digest('SHA-256', archive)
  const actualSha256 = bytesToHex(new Uint8Array(digest))
  if (actualSha256 !== expectedSha256) {
    throw new Error('App archive integrity check failed.')
  }
}

export function writeInstalledApps(fs, appsFile, appIds = []) {
  const uniqueIds = [...new Set(['frappe', ...appIds.map(validateAppId)])]
  fs.writeFile(appsFile, `${uniqueIds.join('\n')}\n`)
}

export async function prepareApp({
  pyodide,
  fetchFn,
  app,
  environmentRoot,
  cryptoApi = globalThis.crypto,
}) {
  if (app.pythonDependencies.length) {
    const micropip = pyodide.pyimport('micropip')
    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        await micropip.install(app.pythonDependencies, { keep_going: true })
        break
      } catch (err) {
        if (attempt < 3 && isRetryableMicropipError(err)) {
          await new Promise(r => setTimeout(r, 2000 * attempt))
          continue
        }
        throw err
      }
    }
  }
  const appUrl = app.archiveSha256
    ? `/${app.archive}?sha256=${app.archiveSha256}`
    : `/${app.archive}`
  const archive = await fetchBinary(fetchFn, appUrl)
  if (archive.byteLength !== app.archiveBytes) {
    throw new Error(`App archive size check failed: ${app.id}`)
  }
  await verifyArchive(archive, app.archiveSha256, cryptoApi)
  pyodide.unpackArchive(archive, 'zip', { extractDir: environmentRoot })
}

export async function prepareInstalledApps({
  pyodide,
  fetchFn,
  catalog,
  appIds,
  environmentRoot,
  appsFile,
  cryptoApi = globalThis.crypto,
}) {
  for (const appId of appIds) {
    await prepareApp({
      pyodide,
      fetchFn,
      app: appById(catalog, appId),
      environmentRoot,
      cryptoApi,
    })
  }
  writeInstalledApps(pyodide.FS, appsFile, appIds)
}

export async function installFrappeApp(pyodide, appId) {
  validateAppId(appId)
  pyodide.globals.set('playground_app_id', appId)
  try {
    await pyodide.runPythonAsync('import site_ops; site_ops.install_app(playground_app_id)')
  } finally {
    pyodide.globals.delete('playground_app_id')
  }
}

export async function installCatalogApp({
  pyodide,
  fetchFn,
  catalog,
  appId,
  installedAppIds,
  environmentRoot,
  appsFile,
  cryptoApi = globalThis.crypto,
}) {
  validateAppId(appId)
  if (installedAppIds.includes(appId)) return [...installedAppIds]

  await prepareApp({
    pyodide,
    fetchFn,
    app: appById(catalog, appId),
    environmentRoot,
    cryptoApi,
  })
  const nextAppIds = [...installedAppIds, appId]
  writeInstalledApps(pyodide.FS, appsFile, nextAppIds)
  await installFrappeApp(pyodide, appId)
  return nextAppIds
}

export async function uninstallFrappeApp(pyodide, appId) {
  validateAppId(appId)
  pyodide.globals.set('playground_app_id', appId)
  try {
    await pyodide.runPythonAsync('import site_ops; site_ops.remove_app(playground_app_id)')
  } finally {
    pyodide.globals.delete('playground_app_id')
  }
}

export async function uninstallCatalogApp({
  pyodide,
  catalog,
  appId,
  installedAppIds,
  appsFile,
}) {
  appById(catalog, appId)
  if (!installedAppIds.includes(appId)) return [...installedAppIds]
  await uninstallFrappeApp(pyodide, appId)
  const nextAppIds = installedAppIds.filter(installedAppId => installedAppId !== appId)
  writeInstalledApps(pyodide.FS, appsFile, nextAppIds)
  return nextAppIds
}
