import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// Прокси один и тот же для dev-сервера и для просмотра собранной версии:
// фронтенд всегда ходит в бэкенд через свой же origin.
const proxy = {
  '/api': {
    target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000',
    changeOrigin: true,
  },
}

export default defineConfig({
  plugins: [react()],
  // Собранную версию смотрят тем же `vite preview`, и ей нужен тот же прокси.
  // Она же и рабочий режим: в dev-сборке React создаёт элементы вчетверо
  // дороже, а терминал перерисовывает дерево по каждому опросу.
  preview: {
    port: 4173,
    allowedHosts: true,
    proxy,
  },
  server: {
    port: 5173,
    // Через туннель страница приходит с чужого домена, и Vite по умолчанию
    // такие хосты блокирует. Доступ защищён токеном API, а не именем хоста.
    allowedHosts: true,
    proxy,
  },
})
