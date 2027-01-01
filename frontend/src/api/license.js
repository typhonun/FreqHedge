// src/api/license.js
import http from './http'

export const licenseApi = {
  status: () => http.get('/license/status'),
  activate: (license_key) => http.post('/license/activate', { license_key }),
  deactivate: () => http.post('/license/deactivate'),
  refresh: () => http.post('/license/refresh'),
}
