# Сборка. В образ уезжает только результат: node в рантайме не нужен, а
# dev-сборка React создаёт элементы вчетверо дороже — вкладка на ней падала
# с Out of Memory.
FROM node:22-alpine AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build

# Раздача. nginx отдаёт статику и он же проксирует /api в бэкенд, поэтому
# наружу смотрит один порт, а браузер ходит в API своим же origin — без CORS
# и без второго адреса в закладках.
FROM nginx:alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80
