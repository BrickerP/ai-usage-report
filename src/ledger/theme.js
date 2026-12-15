;(function () {
  const root = document.documentElement
  const picker = document.getElementById('theme')
  const system = window.matchMedia('(prefers-color-scheme: dark)')
  const key = 'compute-ledger.theme'
  let choice = root.dataset.themeChoice
  if (!choice) {
    try {
      choice = localStorage.getItem(key)
    } catch {
      // Some browsers deny file:// documents access to local storage.
    }
  }
  picker.value = choice === 'dark' || choice === 'light' ? choice : 'system'

  function applyTheme() {
    root.dataset.themeChoice = picker.value
    root.dataset.theme = picker.value === 'system' ? (system.matches ? 'dark' : 'light') : picker.value
  }
  picker.addEventListener('change', () => {
    applyTheme()
    try {
      localStorage.setItem(key, picker.value)
    } catch {
      // The choice still applies to this open report.
    }
  })
  system.addEventListener('change', applyTheme)
  applyTheme()
})()
