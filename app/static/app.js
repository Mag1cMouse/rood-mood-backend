const byId = id => document.getElementById(id)
const statusText = byId('status')
const service = byId('service')
const room = byId('room')
const controls = byId('controls')
let playing = false

async function api(path, method = 'GET', body) {
  const token = byId('jwt').value.trim()
  if (!token) throw new Error('Введи токен RoomMood.')
  const headers = { Authorization: 'Bearer ' + token }
  if (body) headers['Content-Type'] = 'application/json'
  const response = await fetch('/api/v1' + path, { method, headers, body: JSON.stringify(body) })
  const data = await response.json()
  if (!response.ok) throw new Error(data.message || data.msg || response.statusText)
  return data
}

function handle(element, event, action) {
  element.addEventListener(event, async e => {
    e.preventDefault()
    statusText.textContent = ''
    try {
      await action()
    } catch (error) {
      statusText.textContent = error.message
    }
  })
}

async function loadServicePlaylists() {
  const list = byId('playlists')
  list.replaceChildren()
  const path = '/users/me/integrations/' + service.value + '/playlists'
  const { items } = await api(path)
  if (!items.length) statusText.textContent = 'Плейлистов пока нет.'
  for (const item of items) {
    const button = document.createElement('button')
    button.textContent = (item.imported ? 'Обновить ' : 'Импортировать ') + item.name
    handle(button, 'click', async () => {
      await api(path + '/import', 'POST', { playlist_id: item.id })
      statusText.textContent = 'Плейлист импортирован.'
    })
    list.append(button)
  }
}

handle(byId('connectForm'), 'submit', async () => {
  await api('/users/me/integrations/' + service.value + '/token', 'POST',
    { access_token: byId('access').value.trim() })
  byId('access').value = ''
  await loadServicePlaylists()
})
handle(byId('load'), 'click', loadServicePlaylists)
service.addEventListener('change', () => {
  byId('playlists').replaceChildren()
  byId('access').value = ''
})

async function refreshPlayer() {
  controls.hidden = true
  const { track, playback } = await api('/rooms/' + room.value + '/playback')
  const title = byId('track')
  title.textContent = track ? track.artist + ' — ' + track.title : 'Трек пока не выбран'
  if (track?.external_url && /^https?:\/\//i.test(track.external_url)) {
    const link = document.createElement('a')
    link.href = track.external_url
    link.textContent = 'Открыть трек'
    link.target = '_blank'
    link.rel = 'noopener noreferrer'
    title.append(' ', link)
  }
  playing = playback.is_playing
  byId('toggle').textContent = playing ? 'Пауза' : 'Играть'
  byId('toggle').disabled = !track
  controls.hidden = false
}

room.addEventListener('input', () => { controls.hidden = true })
handle(byId('roomForm'), 'submit', refreshPlayer)
for (const action of ['previous', 'next', 'toggle']) {
  handle(byId(action), 'click', async () => {
    const path = '/rooms/' + room.value + '/'
    if (action === 'toggle') await api(path + 'playback', 'PUT', { is_playing: !playing })
    else await api(path + action, 'POST')
    await refreshPlayer()
  })
}
