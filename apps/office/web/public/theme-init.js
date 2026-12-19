;(function () {
  var choice = 'system'
  try {
    choice = window.localStorage.getItem('vibe-office-theme') || 'system'
  } catch {
    choice = 'system'
  }
  var dark =
    choice === 'dark' || (choice !== 'light' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches)
  document.documentElement.classList.toggle('dark', dark)
})()
