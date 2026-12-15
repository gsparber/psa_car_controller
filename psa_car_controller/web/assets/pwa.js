/* Register the service worker and show a banner while the app can't reach the server. */
(function () {
  function basePath () {
    try {
      const config = JSON.parse(document.getElementById('_dash-config').textContent)
      return config.requests_pathname_prefix || '/'
    } catch (e) {
      return '/'
    }
  }

  function setOffline (offline) {
    document.documentElement.classList.toggle('app-offline', offline)
  }

  window.addEventListener('online', () => setOffline(false))
  window.addEventListener('offline', () => setOffline(true))

  window.addEventListener('load', function () {
    setOffline(!navigator.onLine)
    const banner = document.createElement('div')
    banner.className = 'offline-banner'
    banner.setAttribute('role', 'status')
    banner.textContent = 'Offline · last known status'
    document.body.appendChild(banner)
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.addEventListener('message', function (event) {
        if (event.data && event.data.type === 'psacc-offline') {
          setOffline(event.data.offline)
        }
        // a new worker took over: only a page of another build is old (a page loaded with the new one is not)
        if (event.data && event.data.type === 'psacc-build' && isOtherBuild(event.data.build)) {
          showUpdate()
        }
      })
      const base = basePath()
      navigator.serviceWorker.register(base + 'sw.js', { scope: base }).then(function (registration) {
        // browsers look for a new worker on a navigation only; an app left open (an iPhone home screen app) asks
        // when it comes back to the front, and every 30 minutes
        const check = function () { registration.update().catch(function () {}) }
        document.addEventListener('visibilitychange', function () {
          if (document.visibilityState === 'visible') check()
        })
        setInterval(check, 30 * 60 * 1000)
      }).catch(function (error) {
        console.warn('service worker registration failed', error)
      })
    }
  })

  function isOtherBuild (build) {
    const meta = document.querySelector('meta[name="psacc-build"]')
    return Boolean(meta && build && meta.getAttribute('content') !== build)
  }

  // A new version is there: a note with a button to reload now; the page reloads by itself when it comes back to
  // the front, the moment nothing is being typed in it
  let updatePending = false
  function showUpdate () {
    if (updatePending) return
    updatePending = true
    const note = document.createElement('div')
    note.className = 'update-note'
    note.setAttribute('role', 'status')
    const text = document.createElement('span')
    text.textContent = 'New version available'
    const button = document.createElement('button')
    button.type = 'button'
    button.className = 'btn btn-sm btn-primary'
    button.textContent = 'Reload'
    button.addEventListener('click', function () { window.location.reload() })
    note.append(text, button)
    document.body.appendChild(note)
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') window.location.reload()
    })
  }
}())
